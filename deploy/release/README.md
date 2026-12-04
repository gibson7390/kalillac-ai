# Kalillac AI release tooling (`deploy/release`)

Reviewed, version-controlled tooling that stages, activates and rolls back one backend release on
the production host. It keeps the existing architecture: immutable release directories
`/opt/kalillac-release-<short>` (a Git checkout of exactly one commit), the shared Python environment
`/opt/kalillac-venv-440924a9`, the root-only production launcher `launch-production.py`, and the
systemd service `kalillac-ai-fastapi-staging.service` pointed at a release by a drop-in.

Only `window.sh` migrates the database, and only inside a fenced window after a verified recovery point
(below). Nothing here edits a unit file, environment file, flag, Nginx, Cloudflare or the
web root, and never deletes a release or rollback directory.

## Files

| File | Role |
|---|---|
| `check.sh` | Read-only status. Identifies the running release from its process and Git content, prints the launcher sha256, flag states (on/off only), database revision. Ends with `READY_TO_STAGE`, `READY_TO_ACTIVATE`, `ACTIVE_<short>` or `NOT_READY`. |
| `stage.sh` | Creates the new release directory beside production. No effect on the service. |
| `activate.sh` | Points the service at the staged release, restarts once, verifies, and rolls back automatically on failure. |
| `rollback.sh` | Manual rollback after a successful activation; refused when the database is not at the previous release's revision. |
| `window.sh` | Activates a release that migrates the database: fence, recovery point, migration, activation. |
| `recoverycheck.py` | Checks the DR tool's inspection of the window's recovery point. |
| `provision_roles.py` | Plans or creates the operator (and optional administration) role an existing database needs before 0022. |
| `restorecheck.py` | Qualifies a restored database before any service may use it (read-only). |
| `rehearsalcheck.py` | Requires a signed, successful restoration-and-migration rehearsal before `window.sh` fences anything. |
| `backup-window.sh` | The scheduled backup: fence, recovery point, service restored, verification recorded for monitoring. |
| `volumecheck.py` | Checks, read-only, that the paths in `ENCRYPTED_PATHS` are on dm-crypt volumes. |
| `lib.sh` | Shared checks (sourced). |
| `preflight.py` | Imports the staged application with the live environment, in a separate process, and checks the resulting objects. |
| `envcheck.py` | Composes the environment systemd will give the **next** start and checks it against the running process, an approved snapshot and the flag/ceiling policy. |
| `bytecheck.py` | Proves every `.pyc` in a release is its source compiled by the service's interpreter. |
| `production.env` | Production environment facts (paths, service, port). No secrets. |
| `releases/<short>.env` | Release facts: commits, reviewed blob, unchanged paths, migration head, database revisions, web root policy, required flag state. Packaged as `release.env`. `releases/N1-0034.env.template` is the launch release, to be pinned to the accepted commit. |
| `package.sh` | Builds the upload package from Git on a workstation. |
| `tests/` | Disposable-environment tests (real systemd), Git provenance test, verifier unit tests and preflight tests (real application). |

Configuration files are `KEY=VALUE`, parsed, never sourced; unknown, duplicate or missing keys are refused
(the migration-window keys and `PREVIOUS_DB_REVISION` / `WEBROOT_POLICY` are optional).

## How Git-tracked integrity and the launcher are handled

A release directory may hold exactly three kinds of files, and each is checked separately:

1. **Tracked files**: every one is re-hashed and compared with the release commit through a throwaway
   index (`git read-tree <commit>` into a temporary `GIT_INDEX_FILE`, then `update-index --refresh` and
   `diff-files`). Neither the stat cache nor the repository's own index is trusted or written. Any
   modified, deleted or mode-changed tracked file is refused.
2. **Untracked files**: must be exactly the allowlist `DEPLOY_ARTIFACTS` (`launch-production.py`). A
   freshly cloned release must have none at all (it is verified *pristine* before the launcher is
   installed). Any other untracked file is refused.
3. **Ignored files**: only Python bytecode under `__pycache__/` is accepted. A fresh checkout must have none.

The launcher is a **deployment artifact**, not source: it is never added to Git, must not be tracked,
must be `root:root 600`, and is copied from the running release and compared by content. `stage.sh`
also requires the operator to pin its sha256 (`LAUNCHER_SHA256`, printed by `check.sh`).
`activate.sh` accepts only a directory produced by `stage.sh` (a marker inside `.git`, outside the
worktree, records the commit, launcher hash and ownership).

## Next-start configuration

The running process's environment is that of its last start. A reloaded `Environment=` drop-in, a
rewritten `EnvironmentFile` or a changed manager environment only takes effect at the next start
(with `NeedDaemonReload=no`). `envcheck.py` composes the next-start environment from systemd's loaded
state over D-Bus (`busctl --json`): manager environment, then `Environment=`, then each
`EnvironmentFile` as it is now (later wins). It requires:

* the policy to hold for the next start: every `FLAGS_OFF` flag off, every `FLAGS_ON` flag on,
  `FLAG_VALUES` exact, `OPENAI_MODEL` unset or approved, provider ceilings on with all nine limits;
* the next-start environment to equal the running process's, except per-start names systemd
  generates and names in `LAUNCHER_ENV_VARS` (exact names the launcher adds or overrides before
  `exec`, values not compared; in production exactly `BRAVE_API_KEY`, which the production launcher
  sets itself (read-only evidence recorded in `production.env`); no wildcard, and a flag, ceiling,
  model, `PYTHON*`, `LD_*`, `OPENAI_*`, `KALILLAC_*` or `PATH` name can never be listed);
* during activation and rollback, equality with the snapshot approved at activation
  (`state/env.approved`: names and per-variable SHA-256, no value).

It runs in every preflight, again immediately before the restart, after the restart, before any
rollback restart (which is refused, `ROLLBACK_INCOMPLETE`, rather than restart the previous release
under an unapproved configuration) and before a manual rollback. Unsupported mechanisms fail closed:
`PassEnvironment=`, `UnsetEnvironment=`, `PAMName=`, `ExecStartPre=`, glob `EnvironmentFile` paths, and
`EnvironmentFile` syntax beyond a strict subset (no backslash, `$`, backtick, CR or inline comment).

Not covered: a change made by root in the moment between the last check and systemd reading the
files during the restart (detected after the restart by the configuration hashes, which then
triggers rollback, which is itself refused under drift); credential files (`LoadCredential=`), which
are files rather than environment; and files the launcher itself reads.

## Bytecode

CPython runs `__pycache__/<module>.<tag>.pyc` instead of `<module>.py` whenever the pyc header matches
the source's mtime and size; `-B` / `PYTHONDONTWRITEBYTECODE` only stop writing. Every pyc in a
release must therefore be its tracked source compiled by the service's own interpreter
(`bytecheck.py`, which compares code objects), be for this interpreter, sit next to its source, and
be inside `__pycache__`. Releases must have one owner and no group/other-writable entry (only that
owner and root can add files). The new release is checked at preflight, again immediately before the
restart and after the start (bytecode the interpreter wrote, or anything planted in between, is
verified then; a mismatch rolls back). The running release's interpreter-written caches are verified
read-only, never cleaned. A fresh stage holds no bytecode, and the preflight import writes none.

## Git provenance

Every security-relevant Git call runs with no inherited `GIT_*` variable, `--no-replace-objects`,
`GIT_NO_REPLACE_OBJECTS=1`, an empty graft file, no system/global configuration or attributes, and
no hooks, fsmonitor or untracked cache. Release repositories must hold no `refs/replace/*`, grafts,
alternates, shallow or linked-worktree files, and only the configuration keys a plain clone writes.
`package.sh` applies the same object rules, so a replacement object cannot substitute either the
tooling scripts or the release tree in the package.

## Mutual exclusion

`stage.sh`, `activate.sh`, `window.sh` and `rollback.sh` take an exclusive, non-blocking `flock` on
`<ROLLBACK_PARENT>/.deploy.lock` (root-only directory) before anything else; a second invocation fails
before changing anything. The kernel releases the lock when the process and any child holding it
exit, including after SIGKILL. The release directory is reserved with an atomic `mkdir` (the only
existence test), cloned in a private `mktemp -d` directory (git's own failure cleanup can only touch
that), and renamed onto the reservation only while it is still the empty directory this run
created. On failure, cleanup removes only directories proven by device and inode to be this run's.

## Process identity (the launcher execs the server)

systemd starts `<venv>/bin/python3 <release>/launch-production.py`; the launcher replaces itself with
the server (`exec`), keeping the PID, so the unit's main process carries the server's argv, not the
launcher's. The running release is proven by all of the following, never by a health response alone:

* the unit's effective `WorkingDirectory` is `<release>/candidate` and its single `ExecStart` is
  `<venv>/bin/python3 <release>/launch-production.py` (the approved launcher);
* the main process's argv is **exactly** `PROCESS_ARGV` (`production.env`: the observed
  `… uvicorn app_fastapi_candidate:api --host 127.0.0.1 --port 8001 --workers 1`), compared argument by
  argument, never as a substring; its executable is the resolved venv interpreter; its cwd is
  `<release>/candidate`; no environment variable points into another release directory;
* the port's listener belongs to that process;
* the release's Git HEAD and every tracked file, and the launcher's content, mode and owner.

## The release pointer drop-in

Earlier releases each added a new drop-in (`z…z-release-<a>.conf` with a longer z prefix each time),
so overrides accumulated. Production also loads `z…z-provider-ceilings.conf` (z-run 96) **after** the
current pointer (z-run 80), so the pointer is not the last drop-in. `activate.sh`:

* finds the **effective** pointer by content: the last loaded drop-in that assigns `WorkingDirectory`
  or `ExecStart`. It must be **exactly** the pointer for the running release (`[Service]`,
  `WorkingDirectory=<release>/candidate`, `ExecStart=`, `ExecStart=<venv python> <release>/launch-production.py`);
  anything else (for example a later override that assigns either key, even to the same value) is an
  unknown override and is refused. Drop-ins after it that assign neither key, such as
  `provider-ceilings.conf`, are reported by key name and kept byte-for-byte;
* replaces it with one pointer at a stable name **at the same position in the load order**: the same
  z prefix with the suffix `-kalillac-active-release.conf` (in production between the f126a245 pointer and
  `provider-ceilings.conf`). It refuses if the current order is not byte order of file names or if the
  name would move. A legacy per-release pointer is moved into the rollback directory, so the drop-in
  count does not grow; later releases rewrite the stable pointer in place;
* after the reload, requires systemd's drop-in list to be exactly the previous list with only the
  pointer replaced, and the provider ceilings (enabled, all nine limits, values by hash) to be
  unchanged in the new process;
* refuses to start if systemd reports `NeedDaemonReload=yes` (unreviewed unit changes would be applied);
* after `daemon-reload` and **before restarting**, reads back the effective `WorkingDirectory` and
  `ExecStart` (exactly one entry), confirms every other drop-in is byte-identical and every other unit
  setting unchanged (hash; `Environment` is never printed).

Older, already-overridden pointer drop-ins are left as they are; removing them is a separate change.

## Failure handling

| Failure | What happens |
|---|---|
| Any preflight check (before the first change) | `FAILED_BEFORE_PRODUCTION_CHANGE`; no reload, no restart. |
| After the pointer swap, before the restart (including Ctrl-C / SSH drop) | Drop-ins restored byte-for-byte, reload, effective unit verified; the original process was never restarted and is verified still serving. `ROLLBACK_RECOVERED`. |
| After the restart | Drop-ins restored, reload, effective unit verified before restarting, previous release restarted, and the running process verified: cwd, exact argv, executable, HEAD and every tracked file, launcher, configuration and provider-ceiling hashes, flags, listener, health. `ROLLBACK_RECOVERED` only if all hold; otherwise `ROLLBACK_INCOMPLETE`. |

Health after a restart means: unit active, a new main PID whose cwd is the release, the port held by
that PID, and `{"status":"ok"}` for 3 consecutive checks 2 s apart, within `HEALTH_TIMEOUT_SECONDS`
(120 s). A unit that enters `failed` fails immediately instead of waiting.

## Releases that migrate the database (`window.sh`)

A release whose `DB_REVISION` differs from `PREVIOUS_DB_REVISION` (in `release.env`; when unset it equals
`DB_REVISION`) moves the schema. The previous release checks no schema version, so it must never run on
the new schema, and nothing may be rolled: the whole application stops for the window (B-5, D-7).

| Script | On a migrating release |
|---|---|
| `stage.sh` | Stages as usual; the database must be at `PREVIOUS_DB_REVISION`. Tables in `EMPTY_TABLES` that the migration will create may be absent. |
| `check.sh` | Expects `PREVIOUS_DB_REVISION` while the previous release runs and `DB_REVISION` once the new one runs; ends `READY_FOR_WINDOW` when staged. |
| `activate.sh` | Refuses before any check. |
| `window.sh` | The only way to activate it (below). |
| `rollback.sh` | Refuses whenever the database is not at the previous release's revision (T-1): after a window, going back means restoring the recovery point (owner decision D-27), which no script here does. |

`window.sh`, as root, interactively (it reads the recovery point from the terminal), holds the deploy lock
throughout:

1. **Preflight**, read-only: everything `activate.sh` checks, plus the migration head equal to
   `DB_REVISION`, the venv importing alembic, SQLAlchemy and psycopg, the migration environment file
   (root, mode 600; checked for names only: a database setting and `KALILLAC_V1_SECURITY_OPERATOR_ROLE`,
   and no `PGOPTIONS`), the DR tool and its custody files, and the roles to fence: `DB_FENCE_ROLES`
   expanded to every non-superuser login role that is a member of one (MD7). The migration login
   (`MIGRATION_DB_ROLE`) must not be among them.
2. **Fence**: the running `WRITER_UNITS` and the service are stopped; no process may remain inside either
   release directory; the fenced roles are set `NOLOGIN` and their sessions terminated; no session of any
   non-superuser role may remain in the database. The migration program then reads the revision while the
   fence holds. `WINDOW_FENCED`.
3. **Recovery point and cutover authorization**: the operator takes a backup with the DR tool and types
   `MIGRATE <point>`. The point is inspected with the operator's identity and custody and must be
   `contents_verified`, from `PREVIOUS_COMMIT` at `PREVIOUS_DB_REVISION`, PostgreSQL 16, created after the
   fence (`recoverycheck.py`). `ABORT` restores the previous release.
4. **Migration**: `alembic upgrade DB_REVISION` from the staged release in a transient systemd unit, as
   `MIGRATION_OS_USER` with `MIGRATION_ENV_FILE`, with `lock_timeout` and `statement_timeout`
   (`MIGRATION_LOCK_TIMEOUT`, default 30s; `MIGRATION_STATEMENT_TIMEOUT`, default none) set through
   `PGOPTIONS` (MD5). Alembic runs all revisions in one transaction: a failure leaves the database at
   `PREVIOUS_DB_REVISION`, and the previous release is restored.
5. **Activation**: the pointer swap of `activate.sh` (the service is stopped, so the previous release is
   never restarted), the fence lifted, the new release started and verified as `activate.sh` verifies it,
   the database at `DB_REVISION` with `EMPTY_TABLES` empty, and the writer units restarted (one that
   references the previous release directory stays stopped). `KALILLAC_RELEASE_<SHORT>_ACTIVATED_MIGRATED`.

| Failure | What happens |
|---|---|
| Preflight or state | `FAILED_BEFORE_PRODUCTION_CHANGE`. |
| Fence, recovery point, `ABORT`, or a migration that did not commit | Fence lifted, previous release started and verified by content and configuration, writers restarted: `WINDOW_ABORTED_RECOVERED`, else `WINDOW_ABORT_INCOMPLETE`. |
| After the migration committed | Service stopped, fence put back, writers left stopped: `WINDOW_HALTED_AFTER_MIGRATION`, naming the recovery point. The previous release is never started on the new schema. |

The window keys in `production.env` are empty until the read-only production inventory and the custody
decisions record them; `window.sh` refuses while any is empty.

### Roles an existing database needs before 0022 (`provision_roles.py`)

Production was provisioned at 0015. Migration 0022 requires the V1 operator role P and verifies its exact
shape, and 0032 grants the owner administration privileges to `KALILLAC_ADMIN_ROLE` when that is set; no
migration creates a role. `provision_roles.py plan|apply --db-os-user postgres --database kalillac
--operator-role P [--admin-role D]` reports or creates exactly those roles (NOLOGIN, NOINHERIT, no
attribute, no membership), in one transaction, and refuses any existing role of the wrong shape without
altering it. Run `plan` in the inventory and `apply` before the window; `KALILLAC_V1_SECURITY_OPERATOR_ROLE`
(and `KALILLAC_ADMIN_ROLE`) in the migration environment file must name them.

### Qualifying a restored database (`restorecheck.py`)

The DR tool restores into a fresh cluster and stops (`restored_isolated_review_required`). Before anything may
serve from a restored database, `restorecheck.py` proves, read-only: the expected revision; no prepared
transaction; the application's login roles (and every member login) still `NOLOGIN` and no non-superuser session
open, so no service has started; the V1 latch still `prepared`; no live authentication material (unrevoked,
unexpired session; unconsumed, unexpired password-reset or email-verification token; open registration intent),
because a historical point must not bring back credentials revoked or used after it; and the Financial
Safeguards tables empty. It prints `RESTORE_QUALIFIED` and the statements that would lift the fence, which it
never runs, or `RESTORE_REFUSED <checks>`. Invalidating live authentication material in place needs the V1
authority (N2 and later): until then a restore that holds any is refused.

`tests/launch-schema-rehearsal.sh` (hosted, `.github/workflows/launch-schema-rehearsal.yml`) runs the launch
database path on the real schema: production-like roles at 0015, `provision_roles.py`, a migration stopped by
its lock timeout and left at 0015, 0015 → 0034, the login fence, a DR backup and restore at 0034, and
`restorecheck.py` qualified with the fence and refused without it. It needs the DR tool in the tree.

### Restoration rehearsal before the migration window (`rehearsalcheck.py`)

A production migration may not run until the exact transition has been rehearsed on real data and succeeded.
`window.sh` refuses in its read-only preflight, before anything is fenced, unless `REHEARSAL_RECEIPT` holds a
receipt, signed by the recovery operator, that `rehearsalcheck.py` accepts. The rehearsal, by the operator, on an
isolated host or cluster with no production credentials, providers or traffic:

1. Take a recovery point of production at `PREVIOUS_DB_REVISION` (the scheduled backup, `backup-window.sh`, or
   one taken in a maintenance window). Both inspections must pass (`contents_verified`).
2. Restore it into a fresh isolated target with the DR tool (`register-target`, `restore`):
   `restored_isolated_review_required`.
3. `restorecheck.py --revision $PREVIOUS_DB_REVISION ...` against the restored database: `RESTORE_QUALIFIED`.
4. From a clean checkout of `RELEASE_COMMIT`, with the fence still holding (application roles NOLOGIN), run
   `alembic upgrade $DB_REVISION` against the restored database as the migration login, with the window's
   `PGOPTIONS` timeouts. It must reach `DB_REVISION`.
5. `restorecheck.py --revision $DB_REVISION ...` again: `RESTORE_QUALIFIED`. The restored environment never
   serves traffic; it is discarded after the review.
6. Write the receipt (the exact format is in `rehearsalcheck.py`; LF line endings, nothing else in it) and sign
   it: `ssh-keygen -Y sign -n kalillac-restore-rehearsal -f <operator key> receipt`, which writes `receipt.sig`
   beside it. Copy both to the production host and set `REHEARSAL_RECEIPT` (and `RECOVERY_OPERATOR_SIGNERS`,
   principal `kalillac-recovery-operator`).

The checker refuses a receipt that is unsigned or signed by anyone else, edited after signing, for another
source commit, source revision, release commit or target revision, a failed restore or qualification, a point
that is not a complete producer-signed point of `RECOVERY_COLLECTION`, a point created after the rehearsal, or a
rehearsal older than `REHEARSAL_MAX_AGE_DAYS` (default 14). The window still takes and verifies its own point
after the fence (`recoverycheck.py`) and still waits for the typed `MIGRATE <point>` authorization.

### Scheduled encrypted backups (`backup-window.sh`)

A recovery point needs every writer stopped (deploy/recovery/README.md), so a scheduled backup is a short
scheduled maintenance window. `backup-window.sh --live release|previous` (root; `deploy/ops/kalillac-backup.service`
and `.timer` templates, daily 04:30 UTC proposed) holds the deploy lock and:

1. preflight, read-only: the running release by content, the database revision, verified encryption at rest
   (production), the recovery user and its private collection, the source profile, the FileStore root and an
   empty mount point, the monitoring user; `--check` stops here and prints `READY_FOR_BACKUP`;
2. stops `BACKUP_QUIET_UNITS` (the monitoring timer and service, the admin server), `WRITER_UNITS` and the
   service, sets the fenced roles `NOLOGIN` and proves no non-superuser session remains (the same fence as
   `window.sh`; the helpers are shared in `lib.sh`);
3. bind-mounts the FileStore read-only, writes a per-run DR source profile (fresh maintenance id, the mount's
   device and inode, the running commit and revision), and runs `recovery.py create` as `RECOVERY_OS_USER`: a dry
   run, then `--apply` with its binding token, within `BACKUP_MAX_FENCE_SECONDS` (900);
4. releases the mount, lifts the fence, starts the service and verifies it by content exactly as before (same
   release, configuration, flags, ceilings), and restarts the stopped units;
5. runs `recovery.py inspect --identity --custody` as `RECOVERY_OS_USER` (`contents_verified`: decrypted and
   checked), signs the exact outcome line with `BACKUP_ATTESTATION_KEY`, and has `tools/ops_record_recovery.py`,
   as `OPS_USER`, record `backup_created` and `contents_verified`. The recorder checks the point's producer
   signature and completion marker and the attestation itself, from copies of public material only.

`BACKUP_VERIFIED <point>` is printed only when monitoring accepted both records. Any failure restores the service
first, then records a failure (`backup_failed`, or `backup_verified_missing` once the verified point ages);
`BACKUP_FAILED_SERVICE_RESTORED`, `BACKUP_FAILED_SERVICE_NOT_RESTORED` (manual action) or `BACKUP_NOT_STARTED`.
The service is down for the fence and the dump only; with the launch's data size, expect one to three minutes
(measure it in the rehearsal before approving the schedule). Off-host replication of complete points stays an
owner decision (deploy/recovery/README.md); this script never deletes, expires or restores anything.

Owner decisions before enabling the timer: the schedule and its downtime; `BACKUP_ATTESTATION_KEY` enrolled in
`RECOVERY_OPERATOR_SIGNERS` as `kalillac-recovery-operator` (the automated verifier); the age identity readable
by `RECOVERY_OS_USER` on the host (needed for `contents_verified`; otherwise verification stays manual and
`backup_verified_missing` will fire); the collection on an encrypted volume (`ENCRYPTED_PATHS`).

### At-rest protection (`volumecheck.py`)

With `ENCRYPTED_PATHS` set in the environment file, `stage.sh` and `window.sh` refuse, and `check.sh` reports,
any listed path whose mount is not backed by a `CRYPT-` device-mapper layer. LVM or RAID over LUKS counts;
tmpfs, network file systems, plain partitions and provider-side encryption do not. Empty means not required,
and every run says so, except in production: there `window.sh` and `reconfigure.sh` refuse an empty
`ENCRYPTED_PATHS`, and `check.sh` reports it. Why this is the launch's at-rest layer: `docs/LAUNCH_ENCRYPTION_BOUNDARY.md`.

### Launch release N1

`releases/N1-0034.env.template` holds the facts for 54e38ecf (0015) → the accepted commit of
`release/launch-0034` (0034): the venv is kept (identical requirement files), the web root is kept
(`WEBROOT_POLICY=unchanged`), and every capability added since 54e38ecf is checked off.

## Production procedure (release 54e38ecf)

On a workstation, from the reviewed tooling commit:

```bash
bash deploy/release/package.sh 54e38ecf ../kalillac-deploy-54e38ecf     # upload every file in it
```

On the server, as root, in Termius (run step 5 inside `tmux`):

```bash
D=/root/kalillac-upload-54e38ecf && cd "$D" && sha256sum -c SHA256SUMS   # 1. every line OK
bash check.sh | tee "check-$(date -u +%H%M%S).txt"                        # 2. read-only, see below
LAUNCHER_SHA256=<hash from step 2> QUARANTINE_EXISTING=1 bash stage.sh 2>&1 | tee stage.log   # 3. STAGED_OK
bash check.sh | tail -n 1                                                 # 4. READY_TO_ACTIVATE
bash activate.sh 2>&1 | tee "activate-$(date -u +%Y%m%dT%H%M%SZ).log"     # 5. owner go: ..._ACTIVATED
bash check.sh | tail -n 1                                                 # 6. ACTIVE_54e38ecf
```

Step 2 must show: running release `/opt/kalillac-release-f347e50f`, HEAD `f347e50f…`, tracked files
exact, effective unit = that release, the f347e50f drop-in marked `EFFECTIVE release pointer`, `provider-ceilings.conf`
after it marked with key names only, `argv = the approved invocation`, provider ceilings enabled,
every `FLAGS_OFF` flag off and `FLAGS_ON` flag on, database revision `0015_finance_ledger` with three
empty Financial Safeguards tables, and the launcher line `root:root 600 sha256 <hash>`; compare that
hash with the one recorded for the f347e50f launcher. The only expected problem is the leftover
`/opt/kalillac-release-54e38ecf` from the failed attempt (`NOT_READY (an unverified … exists)`); step 3
moves it to `/opt/kalillac-rollbacks/quarantine/` (kept) and stages a fresh, verified copy.
If anything else is reported, stop.

Manual rollback after a successful activation:

```bash
ROLLBACK_DIR=<printed by activate.sh> bash rollback.sh    # ROLLED_BACK_TO_f347e50f
```

## Tests

```bash
# Real systemd, disposable host only (CI runner, throwaway VM or WSL), as root:
KALILLAC_PACKAGE_FROM_WORKTREE=1 bash deploy/release/package.sh 54e38ecf /tmp/pkg   # or a committed build
sudo bash deploy/release/tests/disposable-systemd.sh /tmp/pkg /tmp/evidence
# Packaging under Git replacement objects (no root):
bash deploy/release/tests/git-provenance.sh "$PWD" "$(git rev-parse HEAD)"
# Verifier unit tests, and the preflight against the real application (pinned dependencies installed):
python -m pytest deploy/release/tests/test_verifiers.py deploy/release/tests/test_preflight.py deploy/release/tests/test_window_helpers.py deploy/release/tests/test_volumecheck.py -v
```

The disposable test uses a uniquely named transient unit (`/run/systemd/system/kalillac-deploytest-<id>.service`),
real Git clones of f347e50f and 54e38ecf, a launcher that execs a stand-in uvicorn, and drop-ins named
like production's with provider-ceilings.conf after the pointer; the packaged
scripts run unmodified, pointed at a `disposable-test` environment file that `lib.sh` refuses to accept
with production names or paths. `.github/workflows/deploy-tooling-verification.yml` runs both suites.

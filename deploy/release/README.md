# Kalillac AI release tooling (`deploy/release`)

Reviewed, version-controlled tooling that stages, activates and rolls back one backend release on
the production host. It keeps the existing architecture: immutable release directories
`/opt/kalillac-release-<short>` (a Git checkout of exactly one commit), the shared Python environment
`/opt/kalillac-venv-440924a9`, the root-owned production launcher `launch-production.py` (readable by the service's private group once the
service runs as an unprivileged user), and the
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
| `recoverycheck.py` | Checks the DR tool's inspection of a recovery point, bound to this cluster, database, maintenance id and fence window. |
| `migrationcheck.py` | Run through the migration login in `window.sh`: proves which database and role the migration program reaches. |
| `commercialcheck.py` | The production commercial preflight for `reconfigure.sh` (runtime imports, commercial catalog, live process binding). |
| `provision_roles.py` | Plans or creates the operator (and optional administration) role an existing database needs before 0022. |
| `registration_activation.py` | Registration V2 activation of an existing deployment (plan, apply, undo), run only by `reconfigure.sh` for C2R. |
| `restorecheck.py` | Qualifies a restored database before any service may use it (read-only). |
| `restore-handoff.sh` | Puts a qualified restore back into service, fenced: rotation, rebind, payments reconciled, qualified startup, then exposure. |
| `restore_binding.py` | What the restore handoff accepts as recovery authority: a live qualification, the live fence and per-account reconciliation, each judged whole. |
| `STAGING_REHEARSAL.md` | The real-server staging rehearsal (G4, RH-1, RS-1): its own server and `ENVIRONMENT_KIND=staging`, forced failures from real conditions, a restore through the handoff with a verified halt, real password recovery. |
| `recovery_staging.py` | The staging exercise of customer account recovery through the public API; required (by the owner's attestation) before billing (C3). Not packaged; never production. |
| `credential_probe.py` | Typed systemd (D-Bus) evidence of how a unit loads its runtime credential, and the application's actual login. |
| `rehearsalcheck.py` | Requires a signed, successful restoration-and-migration rehearsal before `window.sh` fences anything. |
| `backup-window.sh` | The scheduled backup: fence, recovery point, service restored, verification recorded for monitoring. |
| `volumecheck.py` | Checks, read-only, that paths (derived from the running processes in production, plus `ENCRYPTED_PATHS`) and every swap area are on dm-crypt volumes, every member of the stack. |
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
The single reviewed exception is staging's: in a staging environment accepted by `staging_environment_ok`,
`env_check` passes `--reviewed-pre staging-guards`, which admits exactly the three read-only checks of
`deploy/staging/digitalocean/units/10-staging-guards.conf` for the `kalillac-rehearsal-*` service: the exact
complete list in order (no subset, duplicate or reordering), each with that executable and argv, failure not
ignored, and, read from the typed `ExecStartPreEx` property (`a(sasasttttuii)`), exactly the `privileged`
flag. A missing or differently typed property is refused. Production passes nothing and refuses every `ExecStartPre=`.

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
* one worker, enforced: the account recovery and request throttles and the file locks are in-process
  (`candidate/ACCOUNT_RECOVERY.md`), so `load_all_conf` refuses a `PROCESS_ARGV` that does not name
  `--workers 1` exactly once, or that names `--workers=…`, `-w`, `--reload…` or a missing count. The launcher
  refuses `UVICORN_*` and `WEB_CONCURRENCY` in `LAUNCHER_ENV_VARS`, so no environment can add a worker
  (`single_worker_argv_ok`, `tests/test_edge_fence.py`);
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

`window.sh`, as root, interactively (the operator types the cutover authorization), holds the deploy lock
throughout. Its header lists every step; in short:

1. **Preflight**, read-only. Everything `activate.sh` checks, plus:
   * the migration head equals `DB_REVISION`, and the venv imports alembic, SQLAlchemy and psycopg;
   * the migration environment file: root, mode 600; checked for names only (a database setting,
     `KALILLAC_V1_SECURITY_OPERATOR_ROLE`, no `PGOPTIONS`);
   * the DR tool and its custody files (`dr_inputs_ok`);
   * the edge traffic fence is available (`EDGE_USER`, nft);
   * verified at-rest encryption of every path the database and the application actually use
     (`verify_volume_encryption required <pid>`, below);
   * process isolation of the running application (`verify_process_isolation`, below);
   * the database identity (system identifier, oid, name, data directory, port) and the source schema digest;
   * the DR source profile names this cluster, and the FileStore root it backs up is the one the application uses;
   * the rehearsal receipt: `rehearsalcheck.py`, bound to this cluster's system identifier and this schema digest.
     The rehearsed point is decrypted and bound to this cluster and database (`recoverycheck.py`).

   The roles to fence are `DB_FENCE_ROLES` expanded to every non-superuser login role that is a member of one.
   The migration login (`MIGRATION_DB_ROLE`) and the DR user must not be among them.
   `POST_MIGRATION_LOGIN_ROLES` must be a subset.
2. **Fence**:
   * the running `WRITER_UNITS` and the service are stopped, and no process may remain inside either release
     directory;
   * the fenced roles are set `NOLOGIN` and their sessions terminated;
   * no session of any non-superuser role may remain;
   * the identity is read again;
   * the migration program reads the revision;
   * `migrationcheck.py` proves the migration login reaches exactly the fenced database as exactly
     `MIGRATION_DB_ROLE` (session user, never a superuser) acting as exactly `MIGRATION_OWNER_ROLE` (effective role,
     by `SET LOCAL ROLE` through its explicit membership, inside a read-only transaction): the schema belongs to the
     NOLOGIN owner, so the revision and a per-window nonce set on the database are read back as that role. Nothing
     is granted.
3. **Recovery point**, taken by the window itself under its fence (`dr_create_point`):
   * the FileStore bind-mounted read-only;
   * a fresh maintenance id;
   * a dry run, then `--apply` with its binding token, with the fence shown to hold before and after;
   * the point inspected with the operator's identity and custody (`contents_verified`);
   * bound by `recoverycheck.py` to this cluster and database, this maintenance id, and the interval between the
     fence and the end of the creation.
4. **Cutover authorization**: the operator types exactly `MIGRATE <that point>`. `ABORT` restores the previous
   release. Identity and schema are checked again.
5. **Migration**: `alembic upgrade DB_REVISION` from the staged release, in a transient systemd unit whose name is
   recorded before it starts:
   * it runs as `MIGRATION_OS_USER` with `MIGRATION_ENV_FILE`;
   * `lock_timeout` and `statement_timeout` are set through `PGOPTIONS`;
   * it has `TimeoutStopSec=60s` and `KillMode=control-group`.

   **The exit status decides nothing.** `migration_outcome` first settles the unit: it stops it if it still runs,
   waits until it has ended and no process of the migration user remains, terminates the migration login's
   sessions, and requires no prepared transaction. Only then does it read the database:
   * `not_migrated`: the source revision and exactly the source schema digest;
   * `migrated`: `DB_REVISION` and exactly the rehearsed release schema digest;
   * `unknown`: anything else, including a database that could not be settled, read or identified.
6. **Activation** (`migrated` only):
   * no process of the previous release may remain, and the pointer is swapped;
   * the edge traffic fence is set;
   * runtime access is bound to this release and `DEPLOYMENT_ID` (`rotate_runtime_credentials`): each
     `POST_MIGRATION_LOGIN_ROLES` role gets a new random password, written only to its root-only credential file
     (`RUNTIME_CREDENTIALS`, handed to the service by `LoadCredential=`), and the database receives only its SCRAM
     verifier, on standard input. The preflight refuses any unit other than the service and writers that run the
     new release that loads that file, under any name systemd would follow (symbolic links, credential-store
     names, a directory containing it), and refuses a credential file that is not canonical, is not a regular
     file with exactly one link, lives in a credential store, or is shared by two roles (same path or inode).
     Nothing that loads a credential may run while it is rotated. A worker still holding the previous password
     cannot log in again;
   * only `POST_MIGRATION_LOGIN_ROLES` log in again (`unfence_only`). Every other fenced role, including an old
     worker's login, stays `NOLOGIN`;
   * the new release is started and verified behind the traffic fence (content, configuration, isolation), and
     shown to run on the rotated credentials (`runtime_credentials_consumed`: its loaded configuration loads each
     file, its main process started after the rotation, and the copy systemd gave it equals the rotated file);
     otherwise the window halts with every fenced role `NOLOGIN` and the edge still fenced;
   * the traffic fence is lifted, the public check runs, and no previous-release process may have appeared;
   * writer units are restarted, except any whose unit or triggered unit references the previous release
     directory, or whose unit cannot be read (`writer_may_run_new`). A running writer that loads a credential
     file and cannot be shown to run on the rotated one is stopped (`runtime_credential_writers_settled`).

   Prints `KALILLAC_RELEASE_<SHORT>_ACTIVATED_MIGRATED`.

INT, TERM and HUP are ignored while the failure handling runs, so it always completes.

| Failure | What happens |
|---|---|
| Preflight or state | `FAILED_BEFORE_PRODUCTION_CHANGE`. |
| Fence, recovery point or `ABORT`, or a migration whose settled outcome is `not_migrated` | The database is re-read (identity, source revision, source schema). The previous release is started behind the traffic fence and verified, the fence is proven on the public path (`traffic_fence_proven running`: an edge 5xx, the reject rule's counter rising, the service answering locally), and only then is the fence lifted and the writers restarted: `WINDOW_ABORTED_RECOVERED`. Otherwise, including a fence that is not proven, `WINDOW_ABORT_INCOMPLETE`: the service stopped, its logins fenced again, the traffic fence kept, no writer restarted. |
| Outcome `unknown` (including an interruption the settlement could not resolve) | Nothing is started and nothing is unfenced: `WINDOW_HALTED_OUTCOME_UNKNOWN`. |
| After the migration committed (`migrated`) | The service is stopped, the fence put back, and the writers left stopped: `WINDOW_HALTED_AFTER_MIGRATION`, naming the recovery point. The previous release is never started on the new schema. |

The window keys in `production.env` stay empty until the read-only production inventory and the custody decisions
record them. `window.sh` refuses while any is empty.

### Roles an existing database needs before 0022 (`provision_roles.py`)

Production was provisioned at 0015. Migration 0022 requires the V1 operator role P and verifies its exact
shape, and 0032 grants the owner administration privileges to `KALILLAC_ADMIN_ROLE` when that is set; no
migration creates a role. `provision_roles.py plan|apply --db-os-user postgres --database kalillac
--operator-role P [--admin-role D]` reports or creates exactly those roles (NOLOGIN, NOINHERIT, no
attribute, no membership), in one transaction, and refuses any existing role of the wrong shape without
altering it. Run `plan` in the inventory and `apply` before the window; `KALILLAC_V1_SECURITY_OPERATOR_ROLE`
(and `KALILLAC_ADMIN_ROLE`) in the migration environment file must name them.

### Qualifying a restored database (`restorecheck.py`)

The DR tool restores into a fresh cluster and stops (`restored_isolated_review_required`). A restore is data
recovery only. Nothing may serve from a restored database until `restorecheck.py` prints `RESTORE_QUALIFIED`. It
is read-only and supports schemas 0015, 0034 and 0039, including activated commercial states. It never names a relation
before it knows the revision has it. It proves:

* the expected revision, exactly that revision's tables, and no prepared transaction;
* the application's login roles (and every member login) still `NOLOGIN`, no non-superuser login able to execute
  any V1 account-security authority (`v1_authority_logins`: S and P are `NOLOGIN` whatever `--fenced-role`
  names), and no non-superuser session open;
* no live authentication material:
  * no session the application would accept;
  * no unconsumed, unexpired password-reset or email-verification token;
  * no open registration intent;
  * the V1 latch `prepared`, or `active` for an activated (C1/C2) database (`v1_latch`). An active latch is still
    bound to the deployment and release it was taken from, and with S and P `NOLOGIN` the V1 classifier refuses
    it, so neither startup nor any transition command accepts it while fenced;
* credential and security changes made after the point are reconciled, or the accounts are restricted. Without
  complete evidence, every account must be inactive. With complete evidence (from 0022):
  * an account closed after the point must be inactive, which nothing reverses (`closed_accounts_active`);
  * an account whose credentials or security changed after the point is inactive or held RECOVERABLE: quarantined
    (epoch moved forward), the restore gate `password_reset_required` set, and its stored hash replaced by a
    marker no password verifies against. The printed statements do exactly that, within identity guard v3;
* no closing account active;
* subscription and financial obligations: none, or reconciled against the provider with exactly the restored
  counts;
* the recovery operator's signed reconciliation evidence for this point and this restored database:
  * signed with namespace `kalillac-restore-reconciliation`, principal `kalillac-recovery-operator`
    (`--point`, `--reconciliation`, `--operator-signers`; the format is in the file's docstring);
  * at most 72 hours old.

It prints one JSON line per check, the outcome line that `tools/ops_record_recovery.py qualify` records (point,
restore target, revision, status), then either `RESTORE_QUALIFIED` with the statements that would lift the fence
(it never runs them) or `RESTORE_REFUSED <checks>` with the invalidation statements for the isolated restore (it
never runs them either). `RECOVERY_OPERATOR_SIGNERS` must allow that namespace for the recovery operator.

**An activated database** (latch `active`) needs one more audited step before any service starts:
`tools/v1_security_transition.py rebind --release-sha <release> --expect-target <target identity> --apply` on the
operator's administrative (superuser) login. `--expect-target` is the `target_identity` restorecheck.py qualified
(it prints the command with it): the administrative connection's own cluster and database are read first, and any
other target is refused before anything is recorded or changed. The S and P credential files are read once each,
through one protected file handle, and those bytes are what is installed and fingerprinted. Recovery never exports roles, passwords or memberships, so the operator recreates the cluster's
roles first. The release window then rotates and unfences the runtime logins (R, A) behind the traffic fence, with
the service stopped. `rebind` then runs with the recovery deployment's own S and P credential files. It is refused
before any change unless all of these hold:

* the latch is active;
* `KALILLAC_DEPLOYMENT_ID` names a deployment other than the restored binding's;
* S and P are `NOLOGIN`, and none of R, A, S and P has a session;
* the files are bound to this database instance and that deployment;
* no restored S or P verifier accepts either new password.

In one transaction, S and P get `LOGIN` with only the new verifiers, and the latch is bound to the recovery
deployment and release. The unchanged classifier must accept the result inside that transaction. If S then cannot
log in through the application path, S and P are `NOLOGIN` again, with no password. Every outcome is appended to
the operator record.

A rebind interrupted after its commit is resumed only by the same deployment, and only when its operator record
holds that deployment's own rebind intent:

* S and P can log in: they must be exactly that deployment's binding, release and credentials. Nothing changes; the
  service login is verified again (outcome `resumed`).
* S and P are fenced again with no password: the rebind runs again.
* Anything else under that deployment is refused.

`restorecheck.py` refuses (`v1_authority_logins`) any login that reaches a V1 function's `EXECUTE` grantee by
membership, inherited or `SET ROLE` only (a login with `INHERIT FALSE, SET TRUE` holds no privilege by
`has_function_privilege`, yet can `SET ROLE` and call the function), or that reaches the owner role other than as
the schema's owner.

**The restore handoff** (`restore-handoff.sh <point> <reconciliation.json> <operator signers> <live|test>`, as
root, on the recovery host, with the service stopped) is the only path from a qualified restore to public traffic.
It runs these steps in order, and any failure before the last one halts fenced (`RESTORE_HANDOFF_HALTED`, or
`RESTORE_HANDOFF_HALTED_UNVERIFIED`: below).

Its recovery authority is never a success line, a revision, a file's age or an exit code alone
(`restore_binding.py`). It runs `restorecheck.py` itself, live, with the point, the signed evidence, `DB_NAME`,
`DB_REVISION` and `POST_MIGRATION_LOGIN_ROLES`, and judges every check line, the exact outcome line and the restore
target's identity (`target_identity`: the cluster's system identifier and the database's oid). It records that
binding with the point, the database, the revision, `DEPLOYMENT_ID` and `RELEASE_COMMIT` in
`$ROLLBACK_PARENT/restore-qualification-$DB_NAME` (root 600). Running it again continues a halted handoff only for
exactly that binding; anything else is refused. A halt after this deployment's rebind committed fences S and P again
(`v1_security_transition.py refence --expect-target <identity> --apply`, which refuses any other latch or target
so restored verifiers are never erased; without `--apply` it changes nothing and ends no session), and the next run
redoes the rebind with the same release, target and credential files.

1. Traffic fence on.
2. The live restore fence holds for the qualified target (`restorecheck.py --fence`: every
   `POST_MIGRATION_LOGIN_ROLE`, S and P `NOLOGIN`, no application session). Then the runtime credentials are rotated
   (`rotate_runtime_credentials`: the stored verifier accepts the new password and refuses the old one), then `LOGIN`.
3. The live V1 fence holds (S and P `NOLOGIN`, no application session). Then `rebind` in the service's context.
4. Outstanding payments: `billing_reconcile_all.py --include-active --expect-target <identity>`, the dry run, then
   `--apply --expect-stripe-mode`, through the application's own connection, which must reach the qualified target.
   Both examine every account and say so (`enumeration: complete scanned=N total=N ... target=<identity>`); an
   incomplete enumeration or another target halts fenced. Every listed account must end reconciled or unchanged,
   judged per account: `pending`, `escalated` or `outcome_unknown` halts fenced.
5. Qualified startup, on the same restore target: health, `runtime_credentials_consumed` (typed configuration,
   actual authentication, old passwords refused), the FileStore restored with the database served by the process
   (`restored_filestore_served`), the effective unit and process, the revision and the latch binding.
6. The fence proven on the public path (`traffic_fence_proven`), then lifted. Prints
   `KALILLAC_RESTORE_HANDOFF_COMPLETE`.

**One point, database and FileStore together.** The handoff requires `RECOVERY_TARGET`, the target
deploy/recovery registered and restored into, and `RECOVERY_FILES_ROOT`, the copy of the FileStore the service
is given. In the preflight, `restore_binding.py restored` checks five things:
* the target's identity file names exactly `DB_NAME` (`kalillac_dr_` + the first 16 hex of the target id);
* the live qualified database (`--identity`, `<system identifier>:<oid>` from `restorecheck.py`) is in the
  cluster deploy/recovery registered for the target (its `system_id`; recovery.py enforces that cluster with
  the target's own data directory on every connection), so a same-named database in another cluster is refused;
* its receipt is this point's complete restore;
* the receipt's `identity` (`<system identifier>:<oid>`, which recovery.py reads from the restored database itself
  and requires to be in the registered cluster) equals the live qualified identity exactly, so another database of
  the same cluster, or a receipt that records no identity, is refused;
* `RECOVERY_FILES_ROOT` holds exactly the entries and bytes of `restore/files`. After the start, the
process's `KALILLAC_FILES_ROOT` must be that very directory (device and inode). A release without a FileStore is
accepted only when the point restored no file.

**A halt is verified, never assumed (RH-2).** The halt first puts the edge traffic fence on. It then stops the
service, escalating to `SIGKILL` if the stop fails, and stops every transient unit this run started. If this
deployment's rebind committed, it runs `refence`. The tool shows S and P unable to log in, with no session left
anywhere in the cluster, read in fresh transactions within 15 s; otherwise it fails with `refence_unverified`. The
halt then sets every `POST_MIGRATION_LOGIN_ROLE` to `NOLOGIN` and ends its sessions. Each step is bounded
(`timeout`, `PGCONNECT_TIMEOUT`, `statement_timeout`), and each step's outcome is recorded in
`<state>/halt.txt`, never discarded.

Every condition is then read again, live:
* the edge reject rule for `EDGE_USER` and `LISTEN_PORT`, from `nft`, and shown on the public path: a request
  through the edge answers 5xx while that rule's counter rises (`traffic_fence_proven`; otherwise
  `edge_fence unverified public_path_not_shown_refused`);
* the service inactive, with no main PID;
* every transient unit ended;
* no process of the service's user;
* `restorecheck.py --fence` on the qualified target, judged by `restore_binding.py fence`;
* S and P, through the fence's `v1_authority_logins` and the refence's own counts;
* no session of a fenced role anywhere in the cluster.

`RESTORE_HANDOFF_HALTED` is printed only when every step succeeded and every condition is shown. Otherwise the
halt prints `RESTORE_HANDOFF_HALTED_UNVERIFIED` and names each condition not established. The service is disabled,
so it does not start at boot, when the nft fence is gone. A record,
`$ROLLBACK_PARENT/restore-handoff-unverified-$DB_NAME`, makes the handoff refuse to run again: an operator must
establish the fence by hand, re-enable the service if it was enabled, and remove the record. A halt with no
`EDGE_USER` cannot show the edge fence, so it is always unverified.

**Customer-account recovery after a restore** is restricted and audited. A recoverable account comes back only by
`tools/v1_account_support.py reinstate` (the operator role P, `v1_reinstate`, event `account_reinstate`, the
operator's reason recorded with the operation id), after the operator has confirmed the customer's identity. Its
sessions stay ended, and it can sign in only after a password reset by email (`v1_reset_password`, the only path
that clears the restore gate, with a new credential): the restored credential is never accepted again. An account
closed after the point is inactive and `v1_reinstate` refuses it (`not_quarantined`); no reset is issued to it.

The reset route exists from profile **C2** (`profiles/C2-recovery.env.template`) on. C2 is C1 with
`KALILLAC_ACCOUNT_RECOVERY_ENABLED` on and the email provider settings, and nothing else; billing is still off. C3
(billing) keeps recovery on. C1 keeps recovery off, so on C1 a reinstated customer has no way back to a password:
apply C2 after the restore handoff completes on C1.

In V1 mode, only `v1_issue_reset_token` issues a token, and only to an active account with a verified email that is
neither quarantined nor deletion-requested. Email verification and registration V2 stay off. The reset ends every
session and advances the epoch, and a reset never signs in. The customer then signs in with the new password, and
`v1_issue_session` issues a new session against the new hash only.

`tests/launch-schema-rehearsal.sh` runs the launch database path on the real schema in `window.sh`'s order. It is
hosted, in `.github/workflows/launch-schema-rehearsal.yml`, and needs the DR tool and the full history in the tree.
The steps:

1. every mandatory role, with 0015 built by the previous release's own migrations;
2. the login fence before anything changes, with an open application session ended;
3. a fenced DR point at 0015, bound by `recoverycheck.py`;
4. a migration stopped by its lock timeout and left exactly in the source state; then 0015 → 0039 under the fence,
   with both schema digests;
5. `commercialcheck.py catalog` and `migrationcheck.py` through the migration login acting as the owner role, and
   refused for a direct read, a login without the owner membership, a superuser login and another owner setting;
   then three customers with live sessions seeded (unchanged, credentials changed after the point, closed after it);
   then the C1/C2 commercial state: a live subscription, a pending Checkout and an open dispute, and V1 activated by
   the real `v1_security_transition.py activate`;
6. a fenced DR point at 0039, populated and activated;
7. both points restored in isolation and `RESTORE_QUALIFIED` with signed evidence, and refused for:
   * evidence for the other point;
   * tampered evidence;
   * a fenced role able to log in.

   The populated, activated 0039 restore is made with the source's roles as an operator recreates them
   (`pg_dumpall --roles-only`, with their old verifiers) and fenced. It is first refused (live sessions,
   unrestricted accounts, an active closed account); the printed statements are run with every guard in force; it
   then qualifies with evidence reconciling exactly its obligations (the latch `active`), and is refused for
   unreconciled or mismatched obligations, with S able to log in, and with a login reaching P by `SET ROLE` only.
   Recovery: R and A get new passwords and `LOGIN`. `rebind` is refused with S's restored credential. Interrupted
   after its commit (the service login fails), it leaves S and P fenced with no password; the rerun binds the
   latch with new S and P credentials, and a further rerun is `resumed` without change (`check`: active). Every
   restored credential (R, S, P) is refused. The outstanding payments are listed through R alone
   (`billing_reconcile_all.py --include-active` dry run: U's subscription, S's pending Checkout; no Stripe call).
   P, over its new login, reinstates the changed customer (sessions still ended, restore gate and unusable
   credential kept) and is refused for the closed one. Then, through S over its new login:
   * no session is issued while the gate holds, with either credential;
   * a reset token is issued for the reinstated customer, and none for the closed one;
   * the reset succeeds once (`password_reset` event), and its replay is `invalid_token`;
   * a new session is issued with the new hash only, and the restored sessions stay ended;
8. `rotate_runtime_credentials` for both post-migration roles: per role, the new password logs in (libpq, psycopg);
   the previous one, the stored verifier and the unix socket are refused.

### Restoration rehearsal before the migration window (`rehearsalcheck.py`)

A production migration may not run until the exact transition has been rehearsed on real data and succeeded.
`window.sh` refuses in its read-only preflight, before anything is fenced, unless `REHEARSAL_RECEIPT` holds a
receipt, signed by the recovery operator, that `rehearsalcheck.py` accepts. The operator runs the rehearsal on an
isolated host or cluster with no production credentials, providers or traffic:

1. Take a recovery point of production at `PREVIOUS_DB_REVISION`, from the scheduled backup or a maintenance
   window. Both inspections must pass (`contents_verified`).
2. Restore it into a fresh isolated target with the DR tool (`register-target`, `restore`). Expect
   `restored_isolated_review_required`.
3. Run `restorecheck.py --revision $PREVIOUS_DB_REVISION --point <point> --reconciliation ... --operator-signers ...`
   against the restored database. Expect `RESTORE_QUALIFIED`. Then record its schema digest as `source_schema`:
   ```
   bash -c 'source lib.sh; DB_SCHEMA=kalillac; schema_digest_sql' | psql -X -At -v ON_ERROR_STOP=1 -d <restored database>
   ```
   It prints exactly one line of 64 hexadecimal digits. An error `schema digest refused: CHECK <table>.<constraint>:
   ...` means that the schema has no digest (see "Why a restored copy digests like the live database"): stop, no
   receipt can be written.
4. From a clean checkout of `RELEASE_COMMIT`, with the fence still holding (application roles NOLOGIN), run
   `alembic upgrade $DB_REVISION` against the restored database as the migration login, with the window's
   `PGOPTIONS` timeouts. It must reach `DB_REVISION`.
5. Run `restorecheck.py --revision $DB_REVISION ...` again. Expect `RESTORE_QUALIFIED`. Record the digest again as
   `release_schema`. The restored environment never serves traffic; discard it after the review.
6. Write the receipt `kalillac-restore-rehearsal v2`. Its exact format is in `rehearsalcheck.py`; it includes
   `source_system_id` (production's `pg_control_system()` system identifier), `source_schema` and `release_schema`,
   with LF line endings and nothing else. Sign it with
   `ssh-keygen -Y sign -n kalillac-restore-rehearsal -f <operator key> receipt`, which writes `receipt.sig`. Copy
   both to the production host and set `REHEARSAL_RECEIPT` (and `RECOVERY_OPERATOR_SIGNERS`).

The checker refuses a receipt that:
* is unsigned, signed by anyone else, or edited after signing;
* is for another source commit, source revision, cluster, source schema, release commit, target revision or
  release schema;
* has equal schema digests on both sides of a migration;
* records a failed restore or qualification;
* names a point that is not a complete producer-signed point of `RECOVERY_COLLECTION`, or a point created after the
  rehearsal;
* is older than `REHEARSAL_MAX_AGE_DAYS` (default 14).

The window then decrypts the rehearsed point and binds it to this cluster and database. After a `migrated`
outcome, production's schema must equal `release_schema` exactly.

**Why a restored copy digests like the live database.** PostgreSQL prints a CHECK `col IN ('a', 'b')` on a
`character varying` column differently once it has been dumped and restored:
`= ANY ((ARRAY['a'::character varying, 'b'::character varying])::text[])` as created, and
`= ANY (ARRAY[('a'::character varying)::text, ('b'::character varying)::text])` after the restore. Both compare the
column with the same text values. `schema_digest_sql` therefore rewrites exactly that restored form of a CHECK
constraint into the created form (`check_canonical_sql` in `lib.sh`) before digesting it, and only in a definition
whose every literal is plain (letters, digits, space, `_`, `.`, `-`; no quoted identifier, no quote inside a
literal, no empty literal), so the pattern can never be matched across a literal's boundary and make two different
constraints digest alike. Printed SQL alone is not enough either: PostgreSQL resolves a cast of `character varying[]`
to `text[]` through `pg_cast` first, so with a user-defined function-backed cast the created form prints identically
while the stored constraint calls that function, and a restore stores the ordinary per-element cast in its place. The
stored expression (`pg_constraint.conbin`) must therefore prove the ordinary coercion. The restored form is rewritten
only when every array printed that way is stored as explicit per-element relabels of `character varying` literals.
Where the stored expression does not prove it, there is no digest at all. This covers an array of `character varying`
literals stored any other way than under the ordinary per-element cast (a function-backed cast, even one since
dropped), and an array printed in the restored form that is not stored as those relabels. The digest query itself
then fails with `schema digest refused: CHECK <table>.<constraint>: <reason>`, and `schema_digest` fails. Two
different function-backed casts print alike, so no text of theirs is ever fingerprinted. The failure is fail-closed
everywhere the digest is used: no receipt can be written (`rehearsalcheck.py` accepts only 64 hexadecimal digits);
`window.sh` stops before fencing ("the schema digest cannot be read") and again under the fence before migrating;
and after a migration `migration_outcome` settles `unknown`, which halts the window. `psql_ro` discards the error
text: run the command of step 3 above by hand to read the reason. Nothing else is canonicalized, so any other
difference still makes the digests differ and the window refuses. A database that was never
restored digests as before. The M1 staging rehearsal (2026-12-08) found this: without it, the restored 0015 copy never
matched the live schema, so no receipt could be accepted, and a committed migration would have been settled as
`unknown`. Forms that are not canonicalized, such as `NOT IN` (`<> ALL`) on a `character varying` column, would also
print differently after a restore, as would an IN-list with a literal that is not plain. They stay fail-closed: if a later migration adds one, its rehearsal digests differ
and the window refuses before fencing. `tests/schema-digest-roundtrip.sh` (a real PostgreSQL 16 dump and restore) and
step 7a of `tests/launch-schema-rehearsal.sh` (the real 0015 to 0039 migration, then the signed receipt verified)
prove both sides.

**The system interpreter.** The DR tool and the recovery checks run with `SYSTEM_PYTHON=/usr/bin/python3`. On Ubuntu
24.04 that path is the distribution's symlink to `python3.12`, which the `python3-minimal` package owns. Do not replace
it by hand: a package upgrade restores it. The preflight accepts the symlink when the path is root's alone
(`root_interpreter_ok`): at most 8 links, each owned by root; and the interpreter a regular file that only root can
write. Only the last component of a path may be a link. Every directory component, of the path itself and of each
link target followed, is checked as written, from `/` downwards and before anything resolves it: it must not be a
symbolic link, and must be a directory owned by root that nobody else can write. A link's target is read whole
(NUL-terminated, so a trailing newline is not lost and the name checked is the name the kernel follows). A path or
link target is refused before any traversal unless it is made only of letters, digits, `.`, `_`, `+`, `-` and `/`,
with no empty, `.` or `..` component. So `/usr/bin/python3 -> python3.12` passes, and `/bin/python3` does not where
`/bin` is a link to `usr/bin`. Anything else refuses before the fence.

### Scheduled encrypted backups (`backup-window.sh`)

A recovery point needs every writer stopped (deploy/recovery/README.md), so a scheduled backup is a short scheduled
maintenance window. `backup-window.sh --live release|previous [--check] [--scheduled]` runs as root
(`deploy/ops/kalillac-backup.service` and `.timer` templates) and holds the deploy lock.

1. **Preflight**, read-only:
   * the running release by content, and the database revision and identity;
   * verified encryption of every path in use, and process isolation (production);
   * the DR inputs, and a source profile naming this cluster;
   * the FileStore the application uses;
   * the edge traffic fence;
   * the recorder from the release being backed up (`$NEW_RELEASE/candidate/tools/ops_record_recovery.py`,
     verified by content; the previous production release has no recorder).

   The approved next-start configuration is recorded. `--check` stops here and prints `READY_FOR_BACKUP`.
2. **Fence**: the `BACKUP_QUIET_UNITS`, the `WRITER_UNITS` and the service stop, and the fenced roles go `NOLOGIN`
   with no non-superuser session left. This is `window.sh`'s fence; the helpers are shared in `lib.sh`.
3. **Create** under the fence (`dr_create_point`, as in the window).
4. **Restore the service**: the mount is released. If the process never stopped, the fence is lifted and it is
   verified. Otherwise:
   * the edge traffic fence is set;
   * the logins are unfenced;
   * the service is started and verified by content, configuration, flags, ceilings, isolation and approved
     environment;
   * only then is the traffic fence lifted and the writers restarted.

   A process that fails verification is stopped and the database re-fenced, and the traffic fence stays.
5. **Verify**: inspect (`contents_verified`), bind the point to this cluster and this run's fence, sign the exact
   outcome line with `BACKUP_ATTESTATION_KEY`, and record `backup_created` and `contents_verified` as `OPS_USER`.
   Monitoring credits nothing for `backup_created` alone: the point counts only with an attested `contents_verified`
   whose cluster, database, maintenance id and DR deployment label equal what this run verified (`--expect-*`).

`BACKUP_VERIFIED <point>` is printed only when monitoring accepted both records. On failure:
* every failure, including a preflight failure, is recorded as the failure it was. A success line from a step that
  did not finish is never replayed;
* the record's delivery is stated: `MONITORING_FAILURE_RECORDED` or `MONITORING_NOT_TOLD`;
* the outcome is `BACKUP_FAILED_SERVICE_RESTORED`, `BACKUP_FAILED_SERVICE_NOT_RESTORED` (manual action) or
  `BACKUP_NOT_STARTED`;
* INT, TERM and HUP are ignored while the recovery runs.

**The timer stays disabled.** `--scheduled` (the unit's mode) refuses unless the owner wrote
`$ROLLBACK_PARENT/backup-schedule.approved` (root, 600, exactly `kalillac-backup-schedule v1 <RELEASE_COMMIT>`).
The owner writes it only after a staging run that shows:
* `BACKUP_VERIFIED`;
* a forced failure that shows `BACKUP_FAILED_SERVICE_RESTORED` and `MONITORING_FAILURE_RECORDED`.

Other owner decisions:
* the schedule and its downtime;
* `BACKUP_ATTESTATION_KEY` enrolled as `kalillac-recovery-operator`;
* the age identity readable by `RECOVERY_OS_USER`;
* the collection on an encrypted volume.

#### Git `safe.directory` for each release directory (before its first recovery point)

`deploy/recovery/recovery.py` verifies the application checkout named by the source profile whenever it creates a
recovery point (and the `--application` checkout of a restore) by running git as `RECOVERY_OS_USER`, with no
`safe.directory` of its own. The release directories are root-owned, so
git refuses them ("dubious ownership") unless the host lists each one. Without the entry the DR dry run refuses
`application_checkout_unverified`: `backup-window.sh` ends `BACKUP_FAILED_SERVICE_RESTORED` (safe, but no backup),
and `window.sh` fails before the migration and restores the previous release (no cutover).

Which directory each run verifies:
* `window.sh`: the running (previous) release, `OLD_RELEASE`, for the window's own recovery point;
* `backup-window.sh --live release`: the live release; `--live previous`: the previous release.

After `stage.sh` printed `STAGED_OK` for release R, as root, for R's directory (and, before `window.sh`, for the
running release's directory if it is not listed yet):

```bash
git config --system --get-all safe.directory                          # the lines already present
git config --system --add safe.directory <RELEASE_PARENT>/kalillac-release-<first 8 hex of R>
runuser -u <RECOVERY_OS_USER> -- env -i PATH=/usr/bin:/bin HOME=/nonexistent \
    git --no-optional-locks -C <RELEASE_PARENT>/kalillac-release-<first 8 hex of R> rev-parse HEAD   # prints R
```

The entry is per release directory: every successor release needs its own line, and a release's line stays while
`--live previous` points of it are still taken. Never add `safe.directory=*`. Keep the previous `/etc/gitconfig` before
the change. Found by the M1 staging rehearsal (2026-12-09: the first backup of the newly activated release refused
`application_checkout_unverified` until its line was added).

### At-rest protection and process isolation (`volumecheck.py`, `lib.sh`)

In production, `window.sh`, `backup-window.sh`, `reconfigure.sh` and `check.sh` verify the storage the system
actually uses, derived from the running processes. A configured list never substitutes for that coverage. The
derived storage is:
* PostgreSQL's data directory, its WAL directory (the realpath of `pg_wal`), every tablespace and an absolute
  `log_directory`;
* every `KALILLAC_*_ROOT|DIR|DIRECTORY` path in the application's live environment (the FileStore, the
  application state), its temporary spool (`TMPDIR`, else `/tmp`, and `/var/tmp`), the service's systemd
  State/Cache/Logs directories and the journal;
* `OPS_STATE_DIR`, `ROLLBACK_PARENT`, `BACKUP_FILES_ROOT` and `RECOVERY_COLLECTION`;
* every path in `ENCRYPTED_PATHS`, for staging and other paths the derivation cannot see.

Every mount nested below one of these paths is part of it: a plain partition mounted inside the FileStore or at
`pg_wal` fails the check (pseudo file systems such as proc and cgroup are skipped).

A path counts as encrypted only if every block device under its mount reaches a `CRYPT-` device-mapper layer. A
RAID or LVM stack mixing an encrypted and a plain member does not count, and neither does a btrfs file system
whose members cannot all be read. tmpfs counts only together with the swap check. Every swap area must be
encrypted too (`volumecheck.py --swap`).

`verify_process_isolation` requires the application process to have:
* all four UIDs equal and non-root, and no effective or ambient capabilities;
* its unit's `User=` matching that user;
* a user that is none of the operations, recovery, database or migration users;
* each quiet unit running as its own non-root user.

A root application is never "isolated". Outside production, an empty list is reported, not required.

The launcher stays root-owned and never writable by the service. With an unprivileged `User=` it must be
`root:<the service's group> 640`, the group private to that user (no other member, no other user's primary group):
the service can read it and no other account can (`launcher_expected`). `LAUNCHER_OWNER`/`LAUNCHER_MODE`
(`root:root 600`) apply only while the service runs as root.

### Commercial activation N1 → C1 → C2 → C3 (`reconfigure.sh`)

After N1 is active, `reconfigure.sh check|apply profiles/<C1|C2|C3>.env` activates the commercial service in this
order: C1 (accounts, safeguards, no payments), C2 (C1 plus customer account recovery, still no payments), C3 (C2
plus Stripe billing). It moves no code, no schema and no release pointer.

**Account recovery before payments.** No customer pays before they can get back into their account:
* every profile with billing on must keep `KALILLAC_ACCOUNT_RECOVERY_ENABLED` on;
* billing is turned on only when recovery is already in force (C2 applied, not in the same step) and verified:
  * `$ROLLBACK_PARENT/profile/recovery-readiness` (root 600) names this release and `DEPLOYMENT_ID`. reconfigure.sh
    writes it only after a recovery profile was verified: the restarted process serves
    `/api/account/recovery/confirm` (a malformed token answers `400 invalid_or_expired_token`, so no email is
    sent), before the edge was opened. The probe sends the process's own `KALILLAC_SITE_ORIGIN` as `Origin`, as the
    site does; the request-origin guard is unchanged, and the probe also proves it still answers
    `403 origin_rejected` to a foreign Origin and to none;
  * the owner's `$ROLLBACK_PARENT/recovery-staging.approved` (root 600) holds exactly
    `kalillac-recovery-staging v1 <RELEASE_COMMIT> passed`, written after `recovery_staging.py` passed on staging
    for this commit (request, email, one-time token, reset, every session ended, old password refused, sign-in
    with the new one; nothing issued to a closed or unverified account);
  * the route is probed again on the running process before anything changes, and on the restarted billing
    process before the edge is opened.

**Stripe's secrets are systemd credentials only.** No profile names `KALILLAC_STRIPE_SECRET_KEY` or
`KALILLAC_STRIPE_WEBHOOK_SECRET`. With billing on, the preflight (`stripe_credentials_ready`, on the service's own
execution context) requires `LoadCredential=stripe_secret_key:<file>` and `LoadCredential=stripe_webhook_secret:<file>`
exactly once each, each a non-empty regular file (not a link) owned by root with mode 600 or 400, and neither name
assigned in any of the service's environment files. It never reads either file. The drop-in and the files are the
operator's, before C3 (`profiles/C3-billing.env.template`, `docs/STRIPE_TEST_MODE_SETUP.md`).

The verified-email requirement, one-time tokens, session invalidation and closed-account restrictions are the
existing V1 recovery's (`v1_issue_reset_token`, `v1_reset_password`); the profiles change no recovery behaviour.

1. **Preflight**, read-only.
   * The profile states the whole flag policy.
   * Protected AI behaviour (the file assistant and its document-capability prompt, image input, reasoning modes)
     is refused unless the profile changes only those flags. It must also say `PROFILE_AI_BEHAVIOUR=owner-supervised`,
     and the owner must have written `$ROLLBACK_PARENT/ai-behaviour.approved`. F1 is that profile, and it is not
     part of the launch.
   * A profile that turns billing off again is refused; use the spending hold. Once billing has been exposed
     (`$ROLLBACK_PARENT/profile/billing-authority` exists), every profile without billing is refused.
   * Encryption, isolation, the traffic fence, the database and the service's execution context are checked.
   * **The V1 latch:**
     * a profile with V1 account security requires `PROFILE_V1_LATCH=active` and `DEPLOYMENT_ID`;
     * a `prepared` latch is moved during this run: it needs `V1_TRANSITION_ENV_FILE` (root 600, naming exactly
       the administrative URL file, the operator credential file and the operator record) and the E2 tool's own
       `check`;
     * a latch active for another deployment or release is refused.
   * **The production commercial preflight**, `commercialcheck.py`:
     * `imports`: the profile's runtime modules import as the service user;
     * `catalog`: through the migration login acting as the owner role (session `MIGRATION_DB_ROLE`, effective
       `MIGRATION_OWNER_ROLE`, both checked), the database is at this release's head with exactly its commercial
       catalog and closure and spending-hold routines, and it is the same database the database OS user reads.

     `deploy/commercial/preflight.py` is the isolated development profile's check and refuses production.
2. **Drop-in and next start**: the profile drop-in is written. The next start must differ only in the profile's
   names, and must carry exactly `KALILLAC_RELEASE_SHA=<release>` and `KALILLAC_DEPLOYMENT_ID=<DEPLOYMENT_ID>`
   (`envcheck.py --expect`), which application startup binds the latch to.
3. **Fence and E2** (C1 only): the edge traffic fence is set, the writers and the service stopped (no application
   login connected), then the E2 dry run, `activate --release-sha <release> --apply`, and the latch is read back:
   active, bound to this deployment and release. E2 runs in a transient unit with the service's user, group,
   environment files and credentials plus the transition file.
4. **Start behind the fence and verify**:
   * health and the approved environment;
   * release content, isolation, flags and ceilings;
   * `commercialcheck.py app`: the live process is bound to this release and deployment, with safeguards and
     required account limits (and billing for C3) configured;
   * the latch, the inactive routes, the recovery route when recovery is on, and the database.

   With billing on (C3), `credential_probe.py stripe-process` then shows the restarted process holds copies
   equal to the Stripe credential files. It also shows no environment fallback, systemd's credential directory,
   and `KALILLAC_STRIPE_MODE` plus a key of the environment's mode: live in production; test on staging, with
   Stripe's own identification of that key (`$ROLLBACK_PARENT/stripe-test-mode.json`). The fence is then proven
   on the public path (`traffic_fence_proven`).

   Only then is the fence lifted, the public check run and the writers restarted. With billing on (C3), the
   billing authority and the active profile are recorded (synced) BEFORE the fence is lifted: from that moment
   payment obligations can exist.

**Public registration (C2R, then C3R and F1R; owner decisions R1–R3, 2026-12-09).** Registration V2 (email-first)
is activated after C2 and before C3. `profiles/C2R-registration.env.template` is C2 with
`KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED` on. C3R and F1R are C3 and F1 with it kept on. **The activation is
one-way.** The database's registration activation moves from `unactivated` to `active_zero_legacy`, and from then
on a process with V2 off refuses the database. So no profile turns V2 off again: once C2R has run, C3 and F1 are
refused and C3R and F1R are used instead.

`reconfigure.sh` activates registration only when all of the following hold:
* recovery is in force and verified (C2, `recovery_ready`);
* `REGISTRATION_PROTECTED_DIR` is set in production.env;
* the registration role is production.env's `REGISTRATION_ROLE` (empty: `kalillac_registration`). C2R's next
  start must name it as `KALILLAC_MIGRATION_REGISTRATION_ROLE`, and a running process that names a role must name
  the same one. The running `KALILLAC_MIGRATION_OWNER_ROLE` must equal `MIGRATION_OWNER_ROLE`;
* the registration role is in `POST_MIGRATION_LOGIN_ROLES` with its `RUNTIME_CREDENTIALS` file;
* the owner's `$ROLLBACK_PARENT/registration-activation.approved` (root 600) holds exactly
  `kalillac-registration-activation v1 <RELEASE_COMMIT> <DEPLOYMENT_ID> <point>`. The `<point>` is a
  `BACKUP_VERIFIED` recovery point that `dr_inspect_point` and `recoverycheck.py` bind to this cluster, database,
  release and revision, taken within 24 hours. It is checked in the preflight and again behind the fence.

The run:
1. `registration_activation.py plan` checks every precondition while the service still runs. These include no
   account without a verified email, and the registration role being a plain LOGIN role.
2. Behind the fence, with the service and writers stopped and no application session open,
   `registration_activation.py apply` runs these steps in order:
   * writes the keyring, the activation receipt, its evidence and the JSON database credential
     (root:<service group> 0440);
   * replaces the registration login's password (32 random bytes, base64url) by its SCRAM verifier, then the
     LoadCredential file;
   * proves that the login authenticates over TCP as itself with SCRAM, and that the service user reads the four
     files with the release's own strict loader;
   * moves the activation row as the schema owner in one transaction. Migration 0021's guard counts the unverified
     accounts again.
3. The restarted process must answer `GET /api/account/registration-contract` with `email-first-v1`. The tooling
   records C2R as active before opening the edge.

A failure before the row moves is undone (`registration_activation.py undo`: the previous login back, the files
removed) and the previous profile is restored. After the row moves, the tooling keeps the C2R drop-in and
ends `RECONFIGURE_HALTED_REGISTRATION_ACTIVE` after confirming the edge fence or stopping the service. If neither
can be verified, it returns `RECONFIGURE_HALTED_REGISTRATION_UNCONTAINED` for immediate operator containment.
A lost reply to the commit counts as committed unless the database still reads `unactivated`. Returning to
registration off requires restoring the approved preactivation point.

Every later release window (`window.sh`) rotates the registration login like any other. It also writes the new
password into the JSON credential, in the 43-character form the bootstrap requires.

The registration evidence binds the activated database name and endpoint; a recovery target is always another
(`kalillac_dr_*`, a non-production port, served on its socket directory). A restore with active registration is
carried only through `registration_rebind.py` and `REGISTRATION_REBIND_AUTHORIZATION`, a file the recovery
operator signs offline with the key in the fixed owner policy `/etc/kalillac/recovery/operator_signers`
(`ssh-keygen -Y sign -n kalillac-registration-rebind`, principal `kalillac-recovery-operator`). The policy is never
a handoff argument, and it must share no key with the machine-attestation allowlist
`/etc/kalillac/recovery/allowed_signers`. The file has one line each:

    kalillac-registration-rebind v2
    point=<the restore point>
    target=<restorecheck's target_identity: system identifier:database oid>
    recovery_target=<the id deploy/recovery registered for RECOVERY_TARGET>
    database=<DB_NAME>
    endpoint=<RECOVERY_TARGET/socket:port, the unit's KALILLAC_DB_HOST:KALILLAC_DB_PORT>
    deployment=<DEPLOYMENT_ID>
    activation_id=<registration-activation.json's activation_id>
    evidence_sha256=<its evidence_sha256>

Before the handoff, root takes custody of the restored, running target:

    registration_rebind.py custody --recovery-target RECOVERY_TARGET --database DB_NAME

It proves through `/proc` that the live postmaster serves exactly the registered `pg/` on the registered socket and
port. It then makes the root and `socket/` `root:root 0711`, and the registration file `root:root 0444`. `pg/` stays
the database UID's, `0700`. From then on the database UID can't rename `pg/` and can't create, replace or remove
anything in the root or in `socket/`. The application UID only traverses to the socket. A stopped postmaster leaves
the socket unservable (fail closed). Restart procedure, all as root: remove the stale `.s.PGSQL.<port>` and its
`.lock`, give `socket/` back to the database UID, have it start the cluster, then run `custody` again. It changes only
what isn't already sealed, so the rebind's anchor stays valid.

Every database session of the handoff names the target's socket and port explicitly, with every `PG*` variable unset:
`restorecheck.py --db-os-user --socket --port`, then `psql_ro`, `psql_admin`, the rotation and the halt through
`PSQL_ROUTE`. `registration_rebind.py endpoint` verifies custody and the served cluster first. `restorecheck.py`
requires the server reached to report that socket and port.

With billing off at the unit's next start (C2R), the handoff takes `disabled` as its fourth argument instead of a
Stripe mode, and Stripe is never called. The restored database must have no outstanding financial obligation, read
live from exactly the qualified target by `restorecheck.py --obligations`. These counts must all be 0:
* linked subscriptions;
* pending checkouts;
* unsettled reservations;
* open billing cases;
* closures in progress.

The counts are read in the preflight, before the fence and the rotation, and again behind the fence before the
start. Any count, an unreadable state or another target refuses. The running process must show billing off before
exposure. With billing on, Stripe reconciliation is unchanged. `credential_probe.py billing-unit` reads the setting
the way the application does, and refuses a value that is neither on nor off.

If the data and the cluster belong to a database OS user other than the recovery identity the registration names,
`custody`, `endpoint`, `check` and `apply` take it as `--db-os-user`. The handoff passes `DB_OS_USER`.

How the authorization is checked and used:

* **Acquisition.** The authorization, its signature and both allowlists are opened from `/` without following links,
  under root-owned ancestors that are not writable by others. They are read once and verified as those exact bytes,
  and refused if they change during verification.
* **Preflight.** The handoff checks the authorization against the live receipt, the protected files, the qualified
  target and the registered recovery target. Nothing changes on refusal.
* **Publication.** It writes `registration-activation.json.rebind.json` behind the traffic fence. The write uses a
  temporary file, then a no-clobber link, then unlink and fsync. An identical retry completes any interrupted state;
  other bytes are refused. A leftover temporary is removed only when it is provably this tool's own write of these
  bytes: regular, one link, root-owned, `0600` or `0440`, and a prefix of the expected bytes. Any other temporary is
  refused and left in place.
* **Exposure.** It requires the live email-first registration contract before exposure.
* **What the release accepts.** The release accepts the rebind only on the live `target_identity` it names, served
  from that registered target's socket directory. These must be unchanged and still in custody:
  * the target's root, `socket/` and `pg/` inodes;
  * the database UID that owns `pg/`;
  * the registration file's inode and ctime;
  * the ownership and modes.

**Trust boundary.** Root and the host are trusted. The recovery UID is trusted for the restore it performs, until
custody, and not after. These are refused:
* a physical copy of the database and of the recovery artifacts, anywhere else;
* that copy at the same path, once the target registration is copied, re-created or absent;
* a cluster substituted or served beneath the intact root.

Cloning the whole trusted recovery host, root included, is outside this check.

The activation, evidence, keyring and receipt are never rewritten. `REGISTRATION_PROTECTED_DIR` is not in the
recovery point: restore it from custody first on another host. Remove the rebind file before the original database
serves again. Keep public C2R off until this path has been exercised on an activated rehearsal restore.

On failure after a billing profile's exposure (phase `exposed`), nothing is rolled back: billing stays on under
the profile, the service keeps running (started again if it stopped), the writers run, and the run ends
`RECONFIGURE_HALTED_BILLING_LIVE` for the operator. The emergency stop is the spending hold.

On any other failure after the drop-in, the rollback runs behind the fence:
1. the service and writers are stopped;
2. the E2 unit is settled and, if the latch is this run's, `rollback --apply` runs (a V1-off process refuses an
   active latch);
3. the drop-in is restored;
4. the previous policy is started and verified, including the approved previous environment;
5. the fence is proven on the public path (`traffic_fence_proven running`: an edge 5xx, the reject rule's counter
   rising, the service answering locally);
6. only then is the fence lifted, the writers restarted and the public check run: `RECONFIGURE_ROLLED_BACK`.

A failure in phase `dropin` (the process never restarted) restores the drop-in; a fence set in that phase is also
lifted only once proven. Otherwise, including a fence that is not proven, the outcome is
`RECONFIGURE_ROLLBACK_INCOMPLETE`: the fence stays (the service keeps running behind it, or is stopped when no reject
rule holds), no writer is restarted and no public check runs.

**Every lift of the traffic fence follows its proof**, on the forward path and on every recovery path: `window.sh`
(activation, and `restore_previous` after `ABORT` or any failure before the migration committed), `reconfigure.sh`
(activation, and both rollbacks), `backup-window.sh` (`restore_service`) and `restore-handoff.sh`. A run log shows
`traffic fence proven: ...` before each `traffic fence lifted`.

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
python -m pytest deploy/release/tests/test_verifiers.py deploy/release/tests/test_preflight.py deploy/release/tests/test_window_helpers.py \n    deploy/release/tests/test_volumecheck.py deploy/release/tests/test_profiles.py deploy/release/tests/test_rehearsalcheck.py \n    deploy/release/tests/test_window_scripts.py deploy/release/tests/test_migration_outcome.py deploy/release/tests/test_commercialcheck.py -v
```

The disposable test uses a uniquely named transient unit (`/run/systemd/system/kalillac-deploytest-<id>.service`),
real Git clones of f347e50f and 54e38ecf, a launcher that execs a stand-in uvicorn, and drop-ins named
like production's with provider-ceilings.conf after the pointer; the packaged
scripts run unmodified, pointed at a `disposable-test` environment file that `lib.sh` refuses to accept
with production names or paths. `.github/workflows/deploy-tooling-verification.yml` runs both suites.

A **staging** environment file (`ENVIRONMENT_KIND=staging`, through `KALILLAC_DEPLOY_ENV` only) is production's
configuration with nothing of production's: a `kalillac-rehearsal-*` service, a `kalillac_rehearsal*` database, a
`rehearsal-*` deployment, an https origin that is not a production host, files under `/srv/kalillac-rehearsal`,
settings, credentials and recovery keys under `/etc/kalillac-rehearsal`, on a server where the production unit is
not installed. Every production safeguard stays required: the traffic fence, process isolation, verified
encryption, the import preflight and the peer database check (`staging_environment_ok`, `strict_environment`;
`tests/test_staging_environment.py`). Its public checks authenticate through Cloudflare Access with
`EDGE_ACCESS_CREDENTIAL`, a root-only header file curl reads, and refuse redirects. After a recovery, its database
may be the `kalillac_dr_*` database of a recovery target deploy/recovery registered under `/srv/kalillac-rehearsal`
(`RECOVERY_TARGET`, `RECOVERY_FILES_ROOT`); production refuses a staging target. The procedure is
`STAGING_REHEARSAL.md`.

**Public checks and the traffic fence, in every environment.** `edge_get` sends each public request HTTPS only,
with `--max-redirs 0`, and with the Access header file where one is configured (production has none, and
refuses one). A redirect fails the check. An installed rule or a stopped service is never taken as a fence: before
any script lifts it, `traffic_fence_proven` requires an edge 5xx on the public path while the rule's own counter
rises, and the service answering locally (`tests/test_edge_fence.py`).

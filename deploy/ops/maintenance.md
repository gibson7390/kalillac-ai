# Maintenance window: keeping the application writer stopped

This is the operator procedure for a maintenance window on a commercial or staging deployment whose systemd unit
runs the controlled launcher (`candidate/kalillac_server.py`) with the restart policy in
`deploy/ops/kalillac-restart-policy.conf.template` (or the same lines in
`deploy/staging/kalillac-staging.service.template`). A backup is the usual reason: the backup procedure requires
every writer to be stopped **and prevented from restarting** for the whole window, and `Restart=on-failure`, a
dependency, a reboot or another operator could otherwise bring the writer back.

Nothing in this procedure deletes data. The only file it creates and removes is the marker.

Placeholders: `<UNIT_NAME>` (for example `kalillac-staging-v1`), `<STATE_DIR>` (the unit's StateDirectory,
normally `/var/lib/<UNIT_NAME>`), `<DEPLOYMENT_ID>`, `<RELEASE_DIR>`, `<VENV>`, `<PORT>`, `<DATABASE>`.

## What is enforced

* When `KALILLAC_MAINTENANCE_FILE` is set and that path exists, the launcher refuses to start. It prints
  `MAINTENANCE_ACTIVE` and exits with status 4 before it takes the singleton, imports the database layer or
  imports the application. `RestartPreventExitStatus=2 3 4` stops systemd from retrying.
* Presence is checked with `lstat`: a symlink counts as present, even a dangling one. If the launcher cannot
  tell whether the marker exists (for example a permission error), it fails closed. It prints
  `MAINTENANCE_MARKER_UNVERIFIABLE error=<class>` and then `MAINTENANCE_ACTIVE`, and exits 4.
* A relative path, or an unreplaced placeholder such as `<STATE_DIR>/MAINTENANCE`, is a configuration error:
  the launcher prints `LAUNCHER_CONFIG_INVALID` and exits 2, which is also never restarted automatically.

## What is NOT enforced

* **A running process is not stopped by creating the marker.** The launcher looks at the marker only when it
  starts. Stop the unit, as below. A launcher that started just before the marker appeared keeps running until it
  is stopped.
* **Other writers are not fenced.** The marker stops only units that run the launcher with this variable. Stop
  and disable anything else that writes to the same database or file root for the whole window, and verify it is
  not running:
  * billing reconciliation (`tools/billing_reconcile_all.py --apply`, `tools/reconcile_billing_account.py`) and
    any timer the owner installs for it;
  * data-lifecycle cleanup (`tools/data_lifecycle.py files|usage --apply`) and any cleanup timer;
  * the private owner administration server (`tools/owner_admin_server.py`: reconcile, cancel and closure
    requests write) and operator tools such as `tools/finance_ledger_admin.py` and `tools/v1_account_support.py`.

  No timer units are defined in this repository today. If the host has timers, list them with
  `systemctl list-timers --all` and stop each one that starts a writer. Read-only operations checks (dry-run
  listings, preflights, health probes) may keep running; they do not write.
* **Production's current unit is not covered.** Production runs uvicorn directly through the reviewed release
  tooling (`deploy/release`), not through this launcher with these variables. This procedure does not apply to it
  and must not be used as if it did.
* **The marker is not a security boundary.** The state directory belongs to the service user, so that user could
  remove a root-owned file in it. The launcher never removes the marker. The marker is a procedural fence against
  accidental restarts, not protection against a compromised service.
* Incoming Stripe webhooks fail while the application is stopped. Stripe retries failed deliveries on its own
  schedule. After the window, run a billing reconciliation dry run if the window was long.

## Entering maintenance

1. Check that the unit carries the policy. Both values must be printed, and the marker path must be the one you
   will create:

   ```sh
   systemctl show <UNIT_NAME> -p Environment -p RestartPreventExitStatus -p StartLimitBurst
   ```

2. Create the marker **first**, so that any start from now on is refused. It must be owned by root, with mode
   0644, in the unit's state directory:

   ```sh
   sudo install -o root -g root -m 0644 /dev/null <STATE_DIR>/MAINTENANCE
   ls -l <STATE_DIR>/MAINTENANCE
   ```

3. Stop the unit. The launcher drains gracefully; after `TimeoutStopSec=30` systemd kills it:

   ```sh
   sudo systemctl stop <UNIT_NAME>
   ```

4. Verify that the process is gone:

   ```sh
   systemctl is-active <UNIT_NAME>                  # inactive (or failed)
   systemctl show <UNIT_NAME> -p MainPID --value    # 0
   ```

5. Verify that the singleton lock is free. These are read-only checks.

   Database mode (`KALILLAC_DB_ENABLED=true`, the normal commercial and staging case) uses a PostgreSQL
   session advisory lock:

   ```sh
   cd <RELEASE_DIR>/candidate && <VENV>/bin/python3 -B -c "from kalillac_server import lock_key; \
   k = lock_key('<DEPLOYMENT_ID>') & (2**64 - 1); print(k >> 32, k & 0xffffffff)"
   # prints: HIGH LOW
   sudo -u postgres psql -X -d <DATABASE> -c "SELECT pid, granted FROM pg_locks WHERE locktype = 'advisory' \
   AND classid = '<HIGH>'::oid AND objid = '<LOW>'::oid AND objsubid = 1;"
   # expected: (0 rows)
   ```

   Host mode (database disabled) uses a `flock` on `<lock directory>/<sha256(deployment id)>.lock`:

   ```sh
   lslocks --output PID,TYPE,PATH | grep "$(printf '%s' '<DEPLOYMENT_ID>' | sha256sum | cut -d' ' -f1).lock"
   # expected: no output
   ```

6. Stop the other writers listed under "What is NOT enforced", and verify that they are stopped.

7. Optional: confirm that the fence holds. Running `sudo systemctl start <UNIT_NAME>` must fail at once.
   `journalctl -u <UNIT_NAME> -n 5 --no-pager` shows `MAINTENANCE_ACTIVE`, and the unit is `failed` and not
   restarting. The failed attempt is cleared in step 2 of the next section.

## During maintenance

Do the work, for example the backup. Do not remove the marker until the work is finished and verified.

## Leaving maintenance

1. Remove the marker:

   ```sh
   sudo rm <STATE_DIR>/MAINTENANCE
   ```

2. Clear the failed state and the start-limit counter, then start the unit:

   ```sh
   sudo systemctl reset-failed <UNIT_NAME>
   sudo systemctl start <UNIT_NAME>
   ```

3. Verify readiness:

   ```sh
   systemctl is-active <UNIT_NAME>                                    # active
   journalctl -u <UNIT_NAME> -n 50 --no-pager | grep -x SINGLETON_LOCK_ACQUIRED
   curl -fsS http://127.0.0.1:<PORT>/api/health                       # {"status":"ok"}
   ```

   `SINGLETON_LOCK_ACQUIRED` alone does not mean ready, because it is printed before the application starts.
   The health response does mean ready. If the unit fails instead, read the journal. A startup safety check that
   fails is never bypassed. Fix the cause and repeat step 2.

4. Restart the other writers and timers you stopped.

## If the unit refuses to start for another reason

* `LAUNCHER_CONFIG_INVALID` (exit 2): the launcher's configuration is wrong. For example, the maintenance path is
  not absolute, `KALILLAC_LAUNCHER_DISTINCT_EXITS` is not exactly `1`, or a worker setting is present. Fix the
  unit or environment files, run `systemctl daemon-reload` if the unit changed, then `reset-failed` and `start`.
* `SINGLETON_LOCK_HELD` (exit 3 with distinct exits): another process holds this deployment's singleton. Find it
  with step 5 above and do not start a second instance.
* The start limit is spent (`start-limit-hit`): the unit failed 5 times in 15 minutes. Read the journal and fix
  the cause before `reset-failed`.

## The local preview is unaffected

`candidate/tools/preview_supervisor.py`, which supervises the recovered local preview, does not set
`KALILLAC_MAINTENANCE_FILE` or `KALILLAC_LAUNCHER_DISTINCT_EXITS`. Without them the launcher's markers and exit
statuses are exactly what the supervisor expects: 0, 1 for both failure and a held singleton, and 2. Do not export
either variable in a shell that starts the preview. The supervisor does not know `MAINTENANCE_ACTIVE` or exit 4,
and would treat them as ordinary failures, retrying with backoff until its failure limit.

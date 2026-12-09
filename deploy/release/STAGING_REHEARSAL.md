# The real-server staging rehearsal (G4, RH-1, RS-1)

This is for the operator who runs the rehearsal and for Codex, who reviews its logs. It starts only with the owner's
written authorization for a staging server, Stripe **test** mode and a real email provider. Nothing here touches
production: no production host, file, unit, database, role, key, credential, DNS record or traffic.

The rehearsal runs the reviewed `deploy/release` tooling unchanged, on a server of its own, against synthetic
data. It closes three blockers in `docs/LAUNCH_INTEGRATION.md`:

* **G4 / B-18:** `window.sh`, `backup-window.sh` and `reconfigure.sh` end to end under real systemd, including
  their forced failures;
* **RH-1:** a qualified restore brought back through `restore-handoff.sh`, with an induced halt shown to be fenced
  and then completed;
* **RS-1:** real customer password recovery by email (`recovery_staging.py`), and recovery of a restored
  customer.

**No failure is simulated.** Every failure below comes from a real condition on the server: an open database
session, a killed process, or a lock held by another session. Each one is then caught by the tooling's own
checks. Do not edit a script, change a check, set an environment variable the tooling does not document, or type a
success line yourself. If a step cannot fail the way it is written, stop and record that. Do not work around it.

## 1. What makes it staging (enforced by `lib.sh`)

The tooling accepts `ENVIRONMENT_KIND=staging` only through `KALILLAC_DEPLOY_ENV`, and only if
`staging_environment_ok` passes. Every `window.sh`, `backup-window.sh`, `reconfigure.sh`, `restore-handoff.sh`,
`stage.sh` and `check.sh` run checks this again. `tests/test_staging_environment.py` runs the real function.

| Requirement | Refused otherwise |
| --- | --- |
| Its own server: `systemctl show -p LoadState kalillac-ai-fastapi-staging.service` (production's unit) is `not-found` | a server where production's unit is loaded, masked or not knowable |
| Its own service: `SERVICE=kalillac-rehearsal-<name>.service` | production's unit, a `kalillac-deploytest-*` unit |
| Its own database `kalillac_rehearsal*`, its own deployment `rehearsal-*`. After a recovery: the `kalillac_dr_<16 hex>` database deploy/recovery restored into a target it registered under `/srv/kalillac-rehearsal/` (`RECOVERY_TARGET`, whose identity file must name exactly this `DB_NAME`, and `RECOVERY_FILES_ROOT`, the served copy of its FileStore) | any other name; a `kalillac_dr_*` name without its registered staging target |
| Its public checks authenticate through Cloudflare Access: `EDGE_ACCESS_CREDENTIAL` names a root-only file with exactly `CF-Access-Client-Id: <id>` and `CF-Access-Client-Secret: <secret>`, which curl reads (`-H @file`), so the token is never on a command line or in a log. Redirects are refused, never followed | no Access credential, a public bypass, a redirect (an Access login) taken as an answer |
| Its own https origin, never `kalillac.ai`, `www.kalillac.ai` or the former domain | plain http, a path, a production host |
| Code, state, files, backups and the recovery collection under `/srv/kalillac-rehearsal/` | any other path, or `..` |
| Migration and V1 settings, runtime credentials, recovery keys and signers, backup source, recipients, signing and attestation keys under `/etc/kalillac-rehearsal/` | production's keys or signers, anywhere else |
| Every production safeguard: `APP_PREFLIGHT=import`, `DB_CHECK=psql-peer`, `EDGE_USER` set (the traffic fence), process isolation and verified at-rest encryption | a skipped safeguard; staging is held to production's rules, never to the disposable-test relaxations |

Isolation that the tooling cannot check is also required. The operator confirms it with the read-only commands in
section 3:

* **Network:** the server cannot reach production's database port or SSH. Production cannot reach staging's
  database. The origin is reachable only through Cloudflare Access for the owner (`deploy/staging/CLOUDFLARE-ACCESS.md`).
  Outbound traffic goes only to Stripe, the email provider and the AI providers.
* **Credentials:** staging has its own Stripe **test** key and webhook secret, its own email-provider key with
  sending restricted to the owner's addresses, and its own AI provider keys, each with its own spend limit. No
  production value is ever copied.
* **Data:** synthetic only. No customer data and no recovery point of production ever reaches this server.

## 2. Owner authorizations and inputs (before anything is installed)

| Needed | From |
| --- | --- |
| A server of its own, with root, PostgreSQL 16, nft, systemd and Nginx; its hostname | owner (new expense if it is new) |
| Authorization to use Stripe test mode, the email provider and staging's AI keys for this rehearsal | owner, written |
| Stripe test-mode key, webhook secret and Price ID for staging (`docs/STRIPE_TEST_MODE_SETUP.md`) | owner, written into root-only files on the server, never sent through chat or the repository |
| Email-provider key and verified sender for staging (`candidate/EMAIL_DELIVERY.md`) | owner, as above |
| The recovery operator's own staging signing key (rehearsal, reconciliation and outcome namespaces), and staging's backup signing, attestation and age keys | operator; never production's |
| Two mailboxes the operator can read (customer A, customer B), and one address that is never verified | owner |
| A Cloudflare Access **service token** for this rehearsal's tooling only (the public checks, the traffic-fence proof and the recovery exercise), allowed by staging's Access policy (`deploy/staging/CLOUDFLARE-ACCESS.md`), revoked afterwards | owner, written into a root-only file on the server (section 3, step 5), never sent through chat or the repository |
| The release package: `package.sh` output for `$V`, with `releases/<S>.env` and the previous commit it names | operator, from the reviewed tooling commit |

## 3. Build the server and record its isolation

All as root. Keep a terminal log with `script -f rehearsal-$(date -u +%Y%m%dT%H%M%SZ).log` for the whole
rehearsal. Every outcome line below is evidence.

1. **Users:** `kalillac-rehearsal`, the service user (no login shell). Then the recovery OS user and the ops user,
   as `deploy/release/README.md` describes for production. Then the web server's worker user as `EDGE_USER`.
2. **Encryption:** dm-crypt volumes for `/srv/kalillac-rehearsal` and the PostgreSQL data, WAL and tablespace
   directories, plus encrypted swap. `volumecheck.py` must verify them, as in production (E-1, E-2). This
   rehearses the same maintenance production needs.
3. **PostgreSQL:** one cluster, `16/rehearsal`, on 5432. Provision the roles with `provision_roles.py`
   (`plan`, then `apply`), using the same role layout as production with `rehearsal` names. Then provision
   database `kalillac_rehearsal`, migrated to the previous release's revision **by the previous release's own
   migrations** (`PREVIOUS_COMMIT` in the release file), with synthetic data only.
4. **Previous release:** the previous release runs as `kalillac-rehearsal-app.service`. Build the unit from the
   form in `deploy/staging/kalillac-staging.service.template`, with the rehearsal user, paths and credentials,
   `LoadCredential=` for every runtime credential, and no Stripe or email secret yet. **No provider key:** omit
   the template's `EnvironmentFile=<DIR>/private/provider-keys.env` line. Install the guard drop-in
   `deploy/staging/digitalocean/units/10-staging-guards.conf`: every start of this unit then requires the
   production isolation, and refuses a billable provider key without the approved Financial Safeguards. Provider
   keys are attached only after C1b, by `provider_gate.py attach` (section 4, after C1b).
5. **Environment file:** `/etc/kalillac-rehearsal/staging.env` (root 600). Copy the structure of the reviewed
   `production.env`, then set every value in section 1 to the rehearsal's own. Set `ENVIRONMENT_KIND=staging`.
   Every recovery, backup and ops key must be set, because the staging kind refuses production's. For the
   interruption in section 4, set `MIGRATION_LOCK_TIMEOUT=10min`. If the owner admin server (`deploy/admin/`) runs
   here, name its unit in `WRITER_UNITS` and `BACKUP_QUIET_UNITS` and its login in `DB_FENCE_ROLES`. Otherwise its
   database session makes every window refuse (fail closed). Production's inventory needs the same (D-8).
   Set `EDGE_ACCESS_CREDENTIAL=/etc/kalillac-rehearsal/private/access-service-token` and write that file, root 600,
   from the owner's service token. The Client ID and secret are typed at hidden prompts (never echoed, so never
   in the `script -f` log; never on a command line); the installer writes the two header lines itself:

   ```bash
   install -d -o root -g root -m 700 /etc/kalillac-rehearsal/private
   python3 -I install_credential.py edge-access /etc/kalillac-rehearsal/private/access-service-token
   ```

   `install_credential.py` is `deploy/staging/digitalocean/install_credential.py`. Every other secret in this
   rehearsal (Stripe key, webhook secrets, provider keys) is installed the same way, one kind at a time.
6. **Check isolation and record it** (read-only). Each command must give the expected result:

   ```bash
   systemctl show -p LoadState --value kalillac-ai-fastapi-staging.service        # not-found
   python3 -I /usr/local/lib/kalillac-staging/staging_isolation.py check    # ISOLATION_ENFORCED (against the protected inventory)
   python3 -I /usr/local/lib/kalillac-staging/staging_isolation.py probe    # ISOLATION_PROVEN: ports 22, 80, 443, 5432, with controls
   nft list tables                                                                   # recorded (names only)
   curl -sI https://<staging host>/ | head -3                                       # Access login, not the app
   grep -rl 'sk_live_\|rk_live_' /etc/kalillac-rehearsal /srv/kalillac-rehearsal 2>/dev/null | wc -l   # 0
   ```

   The last command checks only for the presence of a live-mode key. It prints file names and never a value.
   Production's addresses come from the root-only inventory (`deploy/staging/digitalocean/README.md`, step B3) and
   are never typed here: the terminal log is evidence, and the probe prints `origin#1`, never an address.
7. `export KALILLAC_DEPLOY_ENV=/etc/kalillac-rehearsal/staging.env` in the root shell. The first `bash check.sh`
   proves the staging kind is accepted. It must not print `a staging environment must ...`.

## 4. G4: the migration window, the backup window and C1, with their forced failures

Run each script from the uploaded package, after `sha256sum -c SHA256SUMS`. Run every forced failure **before**
the success it protects, so the success is shown on a server that already survived the failure.

W0's point is taken with `backup-window.sh --live previous`, which loads its monitoring recorder from the staged
release. Run W1's `stage.sh` first. Then run W0, and then W1's `check.sh`, which needs `REHEARSAL_RECEIPT`. The receipt's
two schema digests come from the restored copy. They match the live database only through `schema_digest_sql`'s
canonicalization of the restored CHECK form (README, "Why a restored copy digests like the live database"). If a
restored digest still differs from the live one, stop and record it, as the M1 rehearsal did. Never write the live
digest into a receipt.

| # | Action | Real condition that causes the failure | Expected last line(s) |
| --- | --- | --- | --- |
| W0 | Restoration receipt for this cluster: README "Restoration rehearsal before the migration window", steps 1–6, using staging's **own** point. Restore into a second, temporary cluster `16/receipt` on another port, then discard it | none | `RESTORE_QUALIFIED` twice; `rehearsalcheck.py` accepts the signed v2 receipt; set `REHEARSAL_RECEIPT` |
| W1 | `stage.sh`, then `check.sh` | none | `STAGED_OK`, then `READY_FOR_WINDOW` |
| W2 | `window.sh`; at the prompt type `ABORT` | none | `WINDOW_ABORTED_RECOVERED` |
| W3 | `window.sh` while an unfenced login holds a session (below) | a non-superuser login outside `DB_FENCE_ROLES` keeps a session open, so "no session of any non-superuser role" fails during the fence | `WINDOW_ABORTED_RECOVERED`; the previous release is verified |
| W4 | `window.sh`; at the prompt, lock the version table, type `MIGRATE <point>`, hand the lock over to the window's own revision reads, then kill the migration unit while its login waits (below) | the migration's own transient unit is killed with `SIGKILL` mid-transaction | settled `not_migrated` → `WINDOW_ABORTED_RECOVERED`. `WINDOW_HALTED_OUTCOME_UNKNOWN` is also a correct, fenced result: then establish the outcome as the README says and record it. A restart on an unsettled database is a failure of the rehearsal |
| W5 | `window.sh`, `MIGRATE <point>` | none | `KALILLAC_RELEASE_<S>_ACTIVATED_MIGRATED`; `check.sh`: `ACTIVE_<S>` |
| B1 | `backup-window.sh --live release --check` | none | `READY_FOR_BACKUP` |
| B2 | `backup-window.sh --live release` with the unfenced session of W3 open | the fence's "no non-superuser session" check, after the service has stopped | `BACKUP_FAILED_SERVICE_RESTORED`, `MONITORING_FAILURE_RECORDED` |
| B3 | `backup-window.sh --live release` | none | `BACKUP_VERIFIED <point>` |
| C1a | `reconfigure.sh check profiles/C1-commercial.env`, then `apply`; kill the service while it is verified behind the fence (below) | the restarted process dies under the new configuration, after E2 committed | `RECONFIGURE_ROLLED_BACK`, latch `prepared`, the previous policy verified |
| C1b | `reconfigure.sh apply profiles/C1-commercial.env` | none | `KALILLAC_PROFILE_<name>_ACTIVE` (the profile's `PROFILE_NAME`), latch `active rehearsal-… <V>` |

**Billable providers after C1b.** The previous release and N1 run without the Financial Safeguards, so they run
without provider keys (no billable request is possible). Once C1b is active:
`python3 -I provider_gate.py attach` (it reads the running process and requires the approved global, provider and
account ceilings there), then `reconfigure.sh check` and `apply` with the staging-only
`profiles/C1-staging-providers.env` (`deploy/staging/digitalocean/profiles/`: C1 itself, whose only allowed changes
are the three provider key names), then `python3 -I provider_gate.py verify`, which must print
`PROVIDERS_ENABLED_UNDER_SAFEGUARDS` (a new main process whose three keys equal the installed values, and the
ceilings). There is no rollback below C1: with the schema migrated and the V1 latch active, `rollback.sh` to an
earlier release is unsupported and not used; recovery to an earlier release or database state is the fenced
recovery of section 6, whose restored service runs with the safeguards. From then on a restart without those
ceilings refuses to start (`BILLABLE_PROVIDERS_REFUSED`), and the evidence records it. To remove the keys:
`python3 -I provider_gate.py detach` (`PROVIDER_KEYS_DETACHED`: the next start, composed by `envcheck.py`, holds no
key, and no unsupported credential source exists), restart, then `python3 -I provider_gate.py verify-detached` (`PROVIDER_KEYS_ABSENT`).

**The unfenced session (W3, B2).** Create a login outside `DB_FENCE_ROLES` that is not a member of any fenced
role, with peer authentication only:

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin rehearsal_intruder
sudo -u postgres psql -d kalillac_rehearsal -c 'CREATE ROLE rehearsal_intruder LOGIN'     -c 'GRANT CONNECT ON DATABASE kalillac_rehearsal TO rehearsal_intruder'
runuser -u rehearsal_intruder -- psql -d kalillac_rehearsal -c 'SELECT pg_sleep(3600)'   # in another terminal
```

Afterwards, end that session (Ctrl-C), run `DROP ROLE rehearsal_intruder` and `userdel rehearsal_intruder`.

**The lock (W4).** After `MIGRATE` and before it starts the migration unit, the window reads the revision itself
(as the database OS user). A lock taken before `MIGRATE` and simply held therefore blocks the window's own read, and
no migration unit ever starts. The sequence accepted from the M1 rehearsal (2026-12-09):

1. Start `window.sh` in tmux and wait for the prompt (it prints the point).
2. In a second tmux session, a superuser psql session (`\dt *.alembic_version` finds the schema):
   `BEGIN; LOCK TABLE <schema>.alembic_version IN ACCESS EXCLUSIVE MODE;` Confirm in `pg_locks` that the lock is
   granted before typing anything into the window.
3. Type `MIGRATE <point>` in the window.
4. Watch the waiters on the table's lock (`pg_locks` joined with `pg_stat_activity`). While the waiter's `usename`
   is `postgres` (the window's own read), hand the lock over in ONE line in the locking session:
   `ROLLBACK; BEGIN; LOCK TABLE <schema>.alembic_version IN ACCESS EXCLUSIVE MODE;` The waiting read is granted
   first and the new lock queues behind it. Repeat while a `postgres` read waits (2 handovers on 2026-12-09).
5. When `systemctl list-units 'kalillac-migration-*'` shows the unit AND the waiter is the migration login
   (`MIGRATION_DB_ROLE`), run `systemctl kill --signal=SIGKILL <unit>`.
6. `ROLLBACK` in the superuser session and close it. Type nothing else into the window.
7. Expect `SETTLE`, `OUTCOME: not_migrated`, `WINDOW_ABORTED_RECOVERED` (with `traffic fence proven: ...` before
   `traffic fence lifted`), then the independent confirmations.

tmux: send text with `tmux send-keys -t <session> -l '<text>'` and Enter separately, and end psql statements with
`\g`: a trailing semicolon in a send-keys argument is tmux's own separator, and the line is never delivered.

**Git `safe.directory` (before W2 and before B1).** The DR tool verifies a recovery point's application checkout
with git as the recovery OS user, so every release directory it reads needs its own system `safe.directory` line:
the running release before any `window.sh` run (its own recovery point), and the newly activated release before the
first `backup-window.sh --live release` (README, "Git `safe.directory` for each release directory"). Without it the
run refuses `application_checkout_unverified` (M1, 2026-12-09: B3's first attempt).

**The crash during verification (C1a).** When `reconfigure.sh` logs that the service started behind the traffic
fence, run `systemctl kill --signal=SIGKILL kalillac-rehearsal-app.service` before the health checks finish. If
the run ends `RECONFIGURE_NOT_STARTED`, or fails before E2 committed, the forced failure was **not** shown.
Record that, and repeat only after the cause is understood.

**The traffic fence on the public path.** A rule being installed, or the service being stopped, is not evidence
that the fence works. Before `window.sh`, `reconfigure.sh` and `restore-handoff.sh` lift the fence, and before
`backup-window.sh` lifts it after a restart, they send one request (this includes the recovery lifts: `window.sh`
after `ABORT` or a `not_migrated` settlement, W2–W4, and `reconfigure.sh`'s rollback, C1a; an unproven fence stays,
no writer restarts, and the run ends `WINDOW_ABORT_INCOMPLETE` or `RECONFIGURE_ROLLBACK_INCOMPLETE`) through the real public path (Access, the
web server, the service) with the Access token. The fence is proven only if that request gets an edge 5xx
while the reject rule's own nft counter rises, and the service answers on its local port before and after. Each
run logs `traffic fence proven: the public path answered HTTP 502, the fence refused N packet(s) of <EDGE_USER>,
and <service> answers locally`. A run without that line before `traffic fence lifted` has not shown it. A
redirect is refused as a failure, never followed. The restore halt records `edge_fence verified` only on the
same proof.

After every run, confirm independently that the outcome line matches the server's real state. Record these:

```bash
systemctl show -p ActiveState,MainPID kalillac-rehearsal-app.service
nft list ruleset | grep -n 'kalillac' || echo "no fence rule"
sudo -u postgres psql -d kalillac_rehearsal -Atc "SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname LIKE 'kalillac%' ORDER BY 1"
sudo -u postgres psql -d kalillac_rehearsal -Atc "SELECT usename, count(*) FROM pg_stat_activity WHERE datname = current_database() GROUP BY 1"
```

## 5. RS-1: real customer password recovery, then billing (C2, C3)

1. **C2:** `reconfigure.sh apply profiles/C2-recovery.env`, with the email provider's settings. Expect
   recovery-readiness to be written for this release and deployment.
2. **Customer A**, through the real site: register, verify the email and set a password. Then create customer B
   and close B's account (deletion requested). Create the never-verified address C.
3. **The exercise:** `deploy/release/recovery_staging.py`, exactly as its header says. Staging sits behind
   Cloudflare Access, so pass `--access-credential /etc/kalillac-rehearsal/private/access-service-token` to both
   phases (the same root-only file as `EDGE_ACCESS_CREDENTIAL`). The token is sent on every request, never
   printed and never taken from the environment; a redirect is refused, never followed:
   * `request`, with A, `--closed-email` B and `--unverified-email` C;
   * the operator saves A's emailed token in a file, and confirms that B and C received nothing;
   * `complete --no-email-for-closed-and-unverified-confirmed`. Expect `RECOVERY_STAGING_PASSED` and the
     attestation line. The owner writes that line to `$ROLLBACK_PARENT/recovery-staging.approved` (root 600).
4. **Stripe credentials as systemd credentials:**
   * the owner types the test key and webhook secret at `install_credential.py stripe-key` and `stripe-webhook`
     (hidden prompts) into `/etc/kalillac-rehearsal/private/stripe_secret_key` and `.../stripe_webhook_secret`,
     root 600;
   * add `LoadCredential=stripe_secret_key:...` and `LoadCredential=stripe_webhook_secret:...` to the unit's
     drop-in, then run `systemctl daemon-reload`.

   No environment file names either secret. `reconfigure.sh` refuses C3 otherwise: `stripe_credentials_ready`
   reads the unit's entries and its typed effective configuration (`credential_probe.py stripe-unit`). Each
   secret must come from exactly one `LoadCredential=`, with no `LoadCredentialEncrypted=`, `SetCredential*=` or
   `ImportCredential=` for either name and no `KALILLAC_STRIPE_*` fallback in `Environment=`, `PassEnvironment=`
   or any line of an `EnvironmentFile=`.

   **Stripe's own test-mode confirmation for this key.** Staging billing is exposed only after Stripe identified
   the very key file the service loads as a test-mode key. Run `tools/stripe_probes.py` as
   `docs/STRIPE_TEST_MODE_SETUP.md` section 4.1 says, with
   `--key-file /etc/kalillac-rehearsal/private/stripe_secret_key` and
   `--evidence $ROLLBACK_PARENT/stripe-test-mode.json`. The full section 4.1 run serves. The least that serves is
   `--only P1c --price price_...`, whose first call reads the Price and identifies test mode. The evidence must
   record `test_mode_identified: true`.
   `reconfigure.sh` refuses C3 on staging without that root-only file. After the restart, before the billing
   authority is recorded and the fence lifted, `credential_probe.py stripe-process` must print
   `STRIPE_CREDENTIALS_CONSUMED ... mode=test, confirmed by Stripe for this key`. That line shows four things:
   the restarted process has no fallback in its environment; it uses systemd's credential directory; its
   mounted copies equal the files; and the evidence's key fingerprint is the mounted key's.
5. **C3 forced failure after exposure:** `reconfigure.sh apply profiles/C3-billing.env`. After it records the
   billing authority and lifts the traffic fence, kill the service as in C1a, during the public checks. Expect
   `RECONFIGURE_HALTED_BILLING_LIVE`, with the service running again under C3 and billing still on. Billing is
   never switched off. A run that ends otherwise has not shown this failure: record it. Then apply C3 again.
   Expect `KALILLAC_PROFILE_<name>_ACTIVE`, with `KALILLAC_STRIPE_MODE=test`.
6. **Webhook-secret rotation**, as `docs/STRIPE_TEST_MODE_SETUP.md` §5 describes, on the staging endpoint:
   * re-applying the active C3 profile performs the verified restart and ends `KALILLAC_PROFILE_<name>_ACTIVE`.
     Its `stripe-process` line shows that the restarted process holds the new secret's file;
   * then `stripe_webhook_check.py` with the new secret file and
     `--retired-secret-file /root/stripe_webhook_secret.previous` must print `ROTATION: VERIFIED`. That needs
     W1–W6 and W8 to pass: the replacement secret is accepted, and the retired secret alone is refused with 400
     `invalid_signature`;
   * a real test event is delivered 200 with the new secret.

   This is production's restart path for a changed credential, so record it.
7. **Commercial state for the restore:**
   * customer A subscribes with the test card `4242 4242 4242 4242`;
   * customer D opens a Checkout. Then **resolve it before the recovery point**: expire D's session in the
     Stripe Dashboard (test mode), then reconcile D with
     `tools/reconcile_billing_account.py <D> --expect-stripe-mode test --apply`, which must end
     `checkout_expired`. A Checkout that is still payable cannot be reconciled by any restore: the handoff
     halts on it, by design. That payable case is kept as its own refusal control (section 6, step 10);
   * `tools/billing_reconcile_all.py` (dry run) then lists no `checkout_pending` account;
   * confirm the webhook, a duplicate delivery and reconciliation with the procedure in
     `docs/STRIPE_TEST_MODE_SETUP.md`;
   * customer E registers and verifies the email; E's password changes only after the next step's point.

## 6. RH-1: recovery from a point, through the restore handoff, with a verified halt

The database and the FileStore are recovered from **one** verified point, under the name deploy/recovery gives
the database. No tool is bypassed and no name is chosen by hand. `T1` below is a target id (32 lowercase hex);
its database is `kalillac_dr_` followed by the first 16 characters of `T1`.

1. **Point:** D's Checkout is already resolved (section 5, step 7). Run `backup-window.sh --live release` and
   expect `BACKUP_VERIFIED <P1>`. This is the point being recovered. Then E changes the password, so the restore
   holds a credential that was changed after the point.
2. **Loss stand-in:** stop and disable `kalillac-rehearsal-app.service` and cluster `16/rehearsal`. The original
   cluster is now "lost". It stays on disk, untouched, as the comparison.
3. **Restore into a registered target**, exactly as `deploy/recovery/README.md` ("Restoring") says:
   * create the target `/srv/kalillac-rehearsal/recovery-targets/<T1>`, owned by the recovery OS user, holding
     only `pg/` and `socket/`. Initialize a fresh PostgreSQL 16 cluster in `pg/` with a private socket in
     `socket/`, on a port deploy/recovery does not reserve, with no TCP listener;
   * create the empty database `kalillac_dr_<first 16 of T1>` and the source's role names, NOLOGIN;
   * run `recovery.py register-target`, then `restore` for `<P1>`, each as a dry run first and then with its
     bound authorization. Expect `restored_isolated_review_required`. The database and
     `<target>/restore/files` now hold the same point;
   * stop that cluster. Move it to port 5432 and the standard socket directory, which the service and the
     tooling use, and start it. Its system identifier does not change, and the qualification binds to that
     identifier and the database's oid.
4. **The FileStore, as a copy of the restored one:** create `/srv/kalillac-rehearsal/files-t1`, owned by the
   service user with mode 700. Copy `<target>/restore/files/.` into it with `cp -a`, then `chown -R` it to the
   service user. Nothing may write to it before the handoff: the handoff compares it with the restored FileStore,
   entry by entry and byte by byte.
5. **Recovered environment:**
   * copy `staging.env` to `staging-t1.env`, changing `DB_NAME=kalillac_dr_<first 16 of T1>`,
     `RECOVERY_TARGET=/srv/kalillac-rehearsal/recovery-targets/<T1>`,
     `RECOVERY_FILES_ROOT=/srv/kalillac-rehearsal/files-t1` and `BACKUP_FILES_ROOT` to the same directory. The
     staging kind accepts the `kalillac_dr_*` name only for that registered target: its identity file must name
     exactly this database;
   * change the service's database settings to the restored database. **Leave the service's
     `KALILLAC_FILES_ROOT` on the lost system's FileStore (`/srv/kalillac-rehearsal/files`)**: this is the
     intended startup failure of step 6;
   * `export KALILLAC_DEPLOY_ENV=/etc/kalillac-rehearsal/staging-t1.env`. `bash check.sh` must log
     `recovery target: ... registered for kalillac_dr_...`;
   * the recovery operator writes the signed reconciliation evidence for `<P1>` and this database.
6. **Intended startup failure, then the verified halt:** run
   `restore-handoff.sh <P1> <reconciliation.json> <operator signers> test`.
   * the preflight logs `FileStore: /srv/kalillac-rehearsal/files-t1 holds exactly the point's restored FileStore
     (files=N bytes=B tree=...)`;
   * the credential rotation, the rebind and the reconciliation run;
   * at step 5 the service starts on the restored database, but with the lost system's FileStore.
     `restored_filestore_served` refuses it (`FileStore: the process uses /srv/kalillac-rehearsal/files, not
     /srv/kalillac-rehearsal/files-t1`), with no timing involved.

   Expect `RESTORE_HANDOFF_HALTED in phase started`, which means every condition was shown, `edge_fence verified`
   included. Then confirm it independently, with the section 4 commands on the restored database and these:
   * `nft` shows the reject rule for `EDGE_USER` and the listen port;
   * the service is inactive, with no process of its user (`pgrep -u kalillac-rehearsal` is empty);
   * S, P and every `POST_MIGRATION_LOGIN_ROLE` show `rolcanlogin = f`, with no session.

   `RESTORE_HANDOFF_HALTED_UNVERIFIED` is a failure of the rehearsal. Do not clear its record. Report it. A halt
   in any other phase, or a run that completes, has not shown the intended failure: record that.
7. **Completion:** set the service's `KALILLAC_FILES_ROOT=/srv/kalillac-rehearsal/files-t1`, run
   `systemctl daemon-reload`, and run the same command again. It continues only for the recorded binding:
   * the FileStore is compared again (the preflight) and then shown to be the one the started process uses;
   * the rebind is redone with the same release, target and credential files;
   * the reconciliation runs in Stripe test mode: the dry run, then `--apply --expect-stripe-mode test`;
   * the enumeration must be `complete`, with A's subscription and D's resolved Checkout listed and none left
     `pending`, `escalated` or `outcome_unknown`;
   * the fence is proven on the public path before it is lifted.

   Expect `KALILLAC_RESTORE_HANDOFF_COMPLETE`.
8. **Recovery of a restored customer:**
   * E is restored inactive: neither the restored nor the later password signs in;
   * the operator confirms E's identity, then runs `tools/v1_account_support.py reinstate` (dry run, then
     `--apply`, as P, with a reason);
   * E uses "Forgot password" on the site and receives one email. The link works once and a replay is refused;
   * E signs in with the new password only;
   * B (closed) gets no reset;
   * A's subscription is still Premium after reconciliation.
9. **Credential rotation:** every restored runtime credential is refused, and the rotated ones are in use
   (shown by the handoff's `runtime_credentials_consumed`).
10. **Financial refusal control: a payable Checkout is never exposed by a restore.** This is separate from the
    positive recovery and runs after it, so that run is never at stake:
    * on the recovered service, D opens a new Checkout and leaves it payable (not paid, not expired);
    * take point `<P2>`: `backup-window.sh --live release` with `staging-t1.env`, which must print
      `BACKUP_VERIFIED <P2>`;
    * stop the service and the `T1` cluster. Restore `<P2>` into a new target `<T2>` as in steps 3–5, with
      `files-t2` and `staging-t2.env`. This time the service's `KALILLAC_FILES_ROOT` is `files-t2`, so that only
      the Checkout can stop the run;
    * the reconciliation evidence states the restored counts as the operator verified them in the Stripe
      Dashboard: `pending_checkouts: 1`, `reconciled: true`. The qualification can then pass, and the handoff's
      own reconciliation is what must refuse;
    * run `restore-handoff.sh <P2> <reconciliation.json> <operator signers> test`. Expect
      `RESTORE_HANDOFF_HALTED in phase reconciliation`: `reconcile-apply.txt` lists D as `pending` (an open
      Checkout), and the service is never started. Confirm the halt independently, as in step 6.

    Do not pay or expire that Checkout to make the run pass, and do not complete this handoff. The rehearsal
    ends here, fenced.

## 7. Evidence and what it closes

Codex reviews these. Collect them into `/srv/kalillac-rehearsal/evidence/` (root 700), with a `SHA256SUMS`:

* the terminal log;
* each script's own log and state directory (`$ROLLBACK_PARENT`, `<state>/halt.txt`);
* the isolation output from section 3;
* the independent confirmations from sections 4 and 6;
* `recovery_staging.py`'s output;
* the handoff's qualification, reconciliation and completion lines.

None of them may contain a secret. Search them for `sk_`, `whsec_`, `re_` and `password=` before handing them
over.

| Closed by | When |
| --- | --- |
| G4, B-18 | W2–W5, B1–B3 and C1a–C1b each ended with the expected line, and the independent confirmations match |
| RS-1 | `RECOVERY_STAGING_PASSED` for `$V`, and the owner's attestation is written |
| RH-1 | the FileStore bound to `<P1>` in the preflight; `RESTORE_HANDOFF_HALTED in phase started` (the lost FileStore refused) independently confirmed; then `KALILLAC_RESTORE_HANDOFF_COMPLETE`; then sections 6.8 and 6.9 |
| RH-1 financial control | `RESTORE_HANDOFF_HALTED in phase reconciliation` for `<P2>`, with D `pending`, independently confirmed |
| C3 exposure (§0d C2 row) | `RECONFIGURE_HALTED_BILLING_LIVE` with billing still on, then a successful C3 whose `stripe-process` line says `mode=test, confirmed by Stripe for this key` |
| Webhook rotation | `ROTATION: VERIFIED` (W5, W6, W8) after the verified restart |
| Edge fence | every lift of the fence preceded by `traffic fence proven: ...` in the same run |

A rehearsal is evidence for the exact `$V`, tooling commit and server where it ran, and nothing else. A later
integrated release needs its own rehearsal, or an explicit owner decision that the changed files cannot affect
it.

## 8. Afterwards

Stop and disable the rehearsal units. Revoke the Access service token, staging's Stripe test webhook endpoint, and its email and AI keys if
the owner wishes. Remove `rehearsal_intruder` if it is left over. Deleting the server, its clusters or its
evidence is the owner's decision. No tool here does it.

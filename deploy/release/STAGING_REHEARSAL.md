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
| Its own database `kalillac_rehearsal*`, its own deployment `rehearsal-*` | any other name |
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
| A Cloudflare Access **service token** for the recovery exercise only, allowed by staging's Access policy (`deploy/staging/CLOUDFLARE-ACCESS.md`), revoked afterwards | owner |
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
   `LoadCredential=` for every runtime credential, and no Stripe or email secret yet.
5. **Environment file:** `/etc/kalillac-rehearsal/staging.env` (root 600). Copy the structure of the reviewed
   `production.env`, then set every value in section 1 to the rehearsal's own. Set `ENVIRONMENT_KIND=staging`.
   Every recovery, backup and ops key must be set, because the staging kind refuses production's. For the
   interruption in section 4, set `MIGRATION_LOCK_TIMEOUT=10min`. If the owner admin server (`deploy/admin/`) runs
   here, name its unit in `WRITER_UNITS` and `BACKUP_QUIET_UNITS` and its login in `DB_FENCE_ROLES`. Otherwise its
   database session makes every window refuse (fail closed). Production's inventory needs the same (D-8).
6. **Check isolation and record it** (read-only). Each command must give the expected result:

   ```bash
   systemctl show -p LoadState --value kalillac-ai-fastapi-staging.service        # not-found
   timeout 5 bash -c '</dev/tcp/<production host>/5432' && echo REACHABLE || echo blocked   # blocked
   timeout 5 bash -c '</dev/tcp/<production host>/22'   && echo REACHABLE || echo blocked   # blocked
   nft list ruleset | head -50                                                      # recorded
   curl -sI https://<staging host>/ | head -3                                       # Access login, not the app
   grep -rl 'sk_live_\|rk_live_' /etc/kalillac-rehearsal /srv/kalillac-rehearsal 2>/dev/null | wc -l   # 0
   ```

   The last command checks only for the presence of a live-mode key. It prints file names and never a value.
7. `export KALILLAC_DEPLOY_ENV=/etc/kalillac-rehearsal/staging.env` in the root shell. The first `bash check.sh`
   proves the staging kind is accepted. It must not print `a staging environment must ...`.

## 4. G4: the migration window, the backup window and C1, with their forced failures

Run each script from the uploaded package, after `sha256sum -c SHA256SUMS`. Run every forced failure **before**
the success it protects, so the success is shown on a server that already survived the failure.

| # | Action | Real condition that causes the failure | Expected last line(s) |
| --- | --- | --- | --- |
| W0 | Restoration receipt for this cluster: README "Restoration rehearsal before the migration window", steps 1–6, using staging's **own** point. Restore into a second, temporary cluster `16/receipt` on another port, then discard it | none | `RESTORE_QUALIFIED` twice; `rehearsalcheck.py` accepts the signed v2 receipt; set `REHEARSAL_RECEIPT` |
| W1 | `stage.sh`, then `check.sh` | none | `STAGED_OK`, then `READY_FOR_WINDOW` |
| W2 | `window.sh`; at the prompt type `ABORT` | none | `WINDOW_ABORTED_RECOVERED` |
| W3 | `window.sh` while an unfenced login holds a session (below) | a non-superuser login outside `DB_FENCE_ROLES` keeps a session open, so "no session of any non-superuser role" fails during the fence | `WINDOW_ABORTED_RECOVERED`; the previous release is verified |
| W4 | `window.sh`; at the prompt, lock the version table (below), type `MIGRATE <point>`, then kill the migration unit while it waits | the migration's own transient unit is killed with `SIGKILL` mid-transaction | settled `not_migrated` → `WINDOW_ABORTED_RECOVERED`. `WINDOW_HALTED_OUTCOME_UNKNOWN` is also a correct, fenced result: then establish the outcome as the README says and record it. A restart on an unsettled database is a failure of the rehearsal |
| W5 | `window.sh`, `MIGRATE <point>` | none | `KALILLAC_RELEASE_<S>_ACTIVATED_MIGRATED`; `check.sh`: `ACTIVE_<S>` |
| B1 | `backup-window.sh --live release --check` | none | `READY_FOR_BACKUP` |
| B2 | `backup-window.sh --live release` with the unfenced session of W3 open | the fence's "no non-superuser session" check, after the service has stopped | `BACKUP_FAILED_SERVICE_RESTORED`, `MONITORING_FAILURE_RECORDED` |
| B3 | `backup-window.sh --live release` | none | `BACKUP_VERIFIED <point>` |
| C1a | `reconfigure.sh check profiles/C1-commercial.env`, then `apply`; kill the service while it is verified behind the fence (below) | the restarted process dies under the new configuration, after E2 committed | `RECONFIGURE_ROLLED_BACK`, latch `prepared`, the previous policy verified |
| C1b | `reconfigure.sh apply profiles/C1-commercial.env` | none | `KALILLAC_PROFILE_<name>_ACTIVE` (the profile's `PROFILE_NAME`), latch `active rehearsal-… <V>` |

**The unfenced session (W3, B2).** Create a login outside `DB_FENCE_ROLES` that is not a member of any fenced
role, with peer authentication only:

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin rehearsal_intruder
sudo -u postgres psql -d kalillac_rehearsal -c 'CREATE ROLE rehearsal_intruder LOGIN'     -c 'GRANT CONNECT ON DATABASE kalillac_rehearsal TO rehearsal_intruder'
runuser -u rehearsal_intruder -- psql -d kalillac_rehearsal -c 'SELECT pg_sleep(3600)'   # in another terminal
```

Afterwards, end that session (Ctrl-C), run `DROP ROLE rehearsal_intruder` and `userdel rehearsal_intruder`.

**The lock (W4).** Prepare the superuser session before typing `MIGRATE`, after the window prints the point and
the prompt:

```sql
BEGIN; LOCK TABLE <schema>.alembic_version IN ACCESS EXCLUSIVE MODE;   -- \dt *.alembic_version finds it
```

Type `MIGRATE <point>`. The migration now waits on the lock, for up to 10 minutes. Find its unit with
`systemctl list-units 'kalillac-migration-*'`, then run `systemctl kill --signal=SIGKILL <unit>`. Then run
`ROLLBACK` in the superuser session. The window then settles the outcome itself. Do not type anything else into
it.

**The crash during verification (C1a).** When `reconfigure.sh` logs that the service started behind the traffic
fence, run `systemctl kill --signal=SIGKILL kalillac-rehearsal-app.service` before the health checks finish. If
the run ends `RECONFIGURE_NOT_STARTED`, or fails before E2 committed, the forced failure was **not** shown.
Record that, and repeat only after the cause is understood.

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
   Cloudflare Access, so set `KALILLAC_STAGING_ACCESS_CLIENT_ID` and `KALILLAC_STAGING_ACCESS_CLIENT_SECRET` from the
   owner's service token in the operator's shell. They are sent on every request and never printed:
   * `request`, with A, `--closed-email` B and `--unverified-email` C;
   * the operator saves A's emailed token in a file, and confirms that B and C received nothing;
   * `complete --no-email-for-closed-and-unverified-confirmed`. Expect `RECOVERY_STAGING_PASSED` and the
     attestation line. The owner writes that line to `$ROLLBACK_PARENT/recovery-staging.approved` (root 600).
4. **Stripe credentials as systemd credentials:**
   * the owner writes the test key and webhook secret to `/etc/kalillac-rehearsal/private/stripe_secret_key` and
     `.../stripe_webhook_secret`, root 600;
   * add `LoadCredential=stripe_secret_key:...` and `LoadCredential=stripe_webhook_secret:...` to the unit's
     drop-in, then run `systemctl daemon-reload`.

   No environment file names either secret. `reconfigure.sh` refuses C3 otherwise (`stripe_credentials_ready`).
5. **C3 forced failure after exposure:** `reconfigure.sh apply profiles/C3-billing.env`. After it records the
   billing authority and lifts the traffic fence, kill the service as in C1a, during the public checks. Expect
   `RECONFIGURE_HALTED_BILLING_LIVE`, with the service running again under C3 and billing still on. Billing is
   never switched off. A run that ends otherwise has not shown this failure: record it. Then apply C3 again.
   Expect `KALILLAC_PROFILE_<name>_ACTIVE`, with `KALILLAC_STRIPE_MODE=test`.
6. **Webhook-secret rotation**, as `docs/STRIPE_TEST_MODE_SETUP.md` §5 describes, on the staging endpoint:
   * `stripe_webhook_check.py` W6 passes during the overlap;
   * after the restart, the new secret alone is accepted;
   * re-applying the active C3 profile performs the verified restart and ends `KALILLAC_PROFILE_<name>_ACTIVE`.

   This is production's restart path for a changed credential, so record it.
7. **Commercial state for the restore:**
   * customer A subscribes with the test card `4242 4242 4242 4242`;
   * customer D opens a Checkout and leaves it pending;
   * confirm the webhook, a duplicate delivery and reconciliation with the procedure in
     `docs/STRIPE_TEST_MODE_SETUP.md`;
   * customer E registers and verifies the email; E's password changes only after the next step's point.

## 6. RH-1: recovery from a point, through the restore handoff, with a verified halt

1. **Point:** `backup-window.sh --live release`. Expect `BACKUP_VERIFIED <point>`. This is the point being
   recovered. Then E changes the password, so the restore holds a credential that was changed after the point.
2. **Loss stand-in:** stop and disable `kalillac-rehearsal-app.service` and cluster `16/rehearsal`. The original
   cluster is now "lost". It stays on disk, untouched, as the comparison.
3. **Restore:** create a new cluster `16/recovered` (a different system identifier), and an empty database
   `kalillac_rehearsal_r1`. Then run `deploy/recovery/recovery.py register-target`, then `restore`, each as a dry
   run first, then with its bound authorization (`deploy/recovery/README.md`). Expect
   `restored_isolated_review_required`. Move `16/recovered` to port 5432.
4. **Recovered environment:**
   * copy `staging.env` to `staging-r1.env`, changing only `DB_NAME=kalillac_rehearsal_r1`;
   * change the service's database settings to the restored database;
   * `export KALILLAC_DEPLOY_ENV=/etc/kalillac-rehearsal/staging-r1.env`;
   * the recovery operator writes the signed reconciliation evidence for the point and this database.
5. **Induced halt after the rebind:** run `restore-handoff.sh <point> <reconciliation.json> <operator signers> test`.
   When it starts the service for the qualified startup (step 5 of the handoff), kill it with `SIGKILL`.
   Expect `RESTORE_HANDOFF_HALTED`, which means every condition was shown. Then confirm it independently, with
   the section 4 commands on `kalillac_rehearsal_r1` and these:
   * `nft` shows the reject rule for `EDGE_USER` and the listen port;
   * the service is inactive, with no process of its user (`pgrep -u kalillac-rehearsal` is empty);
   * S, P and every `POST_MIGRATION_LOGIN_ROLE` show `rolcanlogin = f`, with no session.

   `RESTORE_HANDOFF_HALTED_UNVERIFIED` is a failure of the rehearsal. Do not clear its record. Report it.
6. **Completion:** run the same command again. It continues only for the recorded binding:
   * the rebind is redone with the same release, target and credential files;
   * the reconciliation runs in Stripe test mode: the dry run, then `--apply --expect-stripe-mode test`;
   * the enumeration must be `complete`, with A's subscription and D's Checkout listed and none left `pending`,
     `escalated` or `outcome_unknown`.

   Expect `KALILLAC_RESTORE_HANDOFF_COMPLETE`.
7. **Recovery of a restored customer:**
   * E is restored inactive: neither the restored nor the later password signs in;
   * the operator confirms E's identity, then runs `tools/v1_account_support.py reinstate` (dry run, then
     `--apply`, as P, with a reason);
   * E uses "Forgot password" on the site and receives one email. The link works once and a replay is refused;
   * E signs in with the new password only;
   * B (closed) gets no reset;
   * A's subscription is still Premium after reconciliation.
8. **Credential rotation:** every restored runtime credential is refused, and the rotated ones are in use
   (shown by the handoff's `runtime_credentials_consumed`).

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
| RH-1 | `RESTORE_HANDOFF_HALTED` independently confirmed, then `KALILLAC_RESTORE_HANDOFF_COMPLETE`, then section 6.7 |
| C3 exposure (§0d C2 row) | `RECONFIGURE_HALTED_BILLING_LIVE` with billing still on, then a successful C3 |

A rehearsal is evidence for the exact `$V`, tooling commit and server where it ran, and nothing else. A later
integrated release needs its own rehearsal, or an explicit owner decision that the changed files cannot affect
it.

## 8. Afterwards

Stop and disable the rehearsal units. Revoke the Access service token, staging's Stripe test webhook endpoint, and its email and AI keys if
the owner wishes. Remove `rehearsal_intruder` if it is left over. Deleting the server, its clusters or its
evidence is the owner's decision. No tool here does it.

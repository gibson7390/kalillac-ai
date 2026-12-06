# Owner administration service (`deploy/admin`)

How to install, configure, start, reach and rotate the private owner administration server and its dashboard
(`candidate/tools/owner_admin_server.py`; API: `docs/OWNER_ADMIN_API.md`; dashboard: `docs/OWNER_DASHBOARD.md`).
Staging first: the acceptance procedure is `docs/OWNER_DASHBOARD_ACCEPTANCE.md`. Nothing here installs anything
by itself, and writing it is not authorization to run it in production.

| File | What it is |
| --- | --- |
| `kalillac-owner-admin.service.template` | The systemd unit: its own user, loopback only, hardened, the database URL as a credential |
| `owner-admin.env.template` | Its settings file (placeholders only): the token digest, the admin role, optional settings |

## What the service may and may not do

* **Process.** One process (uvicorn inside `owner_admin_server.py`), bound to `127.0.0.1:<ADMIN_PORT>`. The unit
  pins the address and blocks every non-loopback packet (`IPAddressDeny=any`, `IPAddressAllow=localhost`), so a
  wrong setting cannot expose it. It is reached only through an SSH tunnel.
* **Identity.** Its own system user, `<ADMIN_USER>`. That user is not the application's user, is not in the
  application's group (so it cannot read the protected files, which are `root:<GROUP> 0440`) and is not the
  monitoring user. The application's state directory and its private and protected directories are also
  `InaccessiblePaths`, so the FileStore (uploaded and generated file content) is out of reach.
* **Database.** Its own login, a member of exactly one `NOLOGIN` administration role that holds the reviewed
  grants (A6, `docs/OWNER_ADMIN_API.md`, "Database privilege boundary"). Before serving, the server checks that
  boundary (`kalillac_admin.config.verify_admin_grants`) and refuses to start (exit 2) on any deviation. Nothing
  in this procedure widens a grant. The URL is a systemd credential (`kalillac_admin_database_url`), never an
  environment variable.
* **Token.** The owner token is never stored on the server: only its SHA-256 digest, in a `root:root 0600`
  environment file.
* **Not configured, on purpose (owner decision ADM-1).** No Stripe key and no V1 operator credential, so
  reconcile, cancel and closure requests return `503 not_configured`. Every view, the support actions, the
  billing-case review and the spending hold work. Closure requests stay with `tools/v1_account_support.py`.

## Placeholders

| Placeholder | Staging | Production |
| --- | --- | --- |
| `<UNIT_NAME>` | the staging unit name (`kalillac-staging-v1`) | an owner choice, not the service's unit name |
| `<DEPLOYMENT_ID>` | staging's deployment id | `DEPLOYMENT_ID` |
| `<ADMIN_USER>`, `<ADMIN_GROUP>` | `kalillac-stg-admin` | `kalillac-owner-admin` |
| `<ADMIN_DIR>` | `/etc/kalillac-stg-admin` | `/etc/kalillac-owner-admin` |
| `<ADMIN_PORT>` | `8072` (8070 stays free for production on a shared host) | `8070` |
| `<RELEASE_DIR>`, `<VENV>` | `REL`, `VENV` of the staging runbook | the running release directory and its venv |
| `<STATE_DIR>` | `/var/lib/<staging unit>` | the service's state directory |
| `<DIR>` | the staging `DIR` (holds `private/` and `protected/`) | the directory holding the service's credential files and V1 protected files |
| `<ADMIN_ROLE>` | `kalillac_stg_admin` | the role given to `provision_roles.py --admin-role` |
| `<ADMIN_LOGIN>` | `kalillac_stg_admin_login` | `kalillac_admin_login` |
| `<RUNTIME_ROLE>` | `kalillac_stg_app` | the runtime login (`kalillac_app` by default) |
| `<DB_NAME>`, `<DB_PORT>` | `kalillac_staging_v1`, the staging cluster's port | `kalillac`, `5432` |
| `<OPS_API_PORT>` | the staging ops API port | `8071` |

If production's directories differ from `<DIR>/private` and `<DIR>/protected`, list the real ones in
`InaccessiblePaths=` (a leading `-` lets a path that does not exist be skipped).

## 1. User, directory and code

As root:

```
adduser --system --group --no-create-home <ADMIN_USER>
id <ADMIN_USER>                                  # only its own group: never the application's or monitoring's
install -d -o root -g root -m 0700 <ADMIN_DIR>
sudo -u <ADMIN_USER> test -r <RELEASE_DIR>/candidate/tools/owner_admin_server.py && echo readable
cd <RELEASE_DIR>/candidate && sudo -u <ADMIN_USER> <VENV>/bin/python3 -B -c "import uvicorn, sqlalchemy, psycopg, kalillac_admin.app"
```

The server must run the **same release** as the serving application. Its privilege check pins the spending-hold
routine and the reviewed grants of that release's schema.

## 2. The database login

The administration grants belong to the `NOLOGIN` role `<ADMIN_ROLE>`, never to the runtime role.

**The role.**
* Production: `provision_roles.py ... --admin-role <ADMIN_ROLE>` creates it before the migration window, and
  `KALILLAC_ADMIN_ROLE=<ADMIN_ROLE>` in the migration environment makes 0032 and 0034 grant it
  (`deploy/release/README.md`, "Roles an existing database needs before 0022").
* Staging, or a database already migrated without it: create it, then run as the owner role exactly the
  statements this release prints. These are 0032's `admin_grant_statements` plus 0034's column grants. The
  administration server requires both sets.

```
sudo -u postgres psql -p <DB_PORT> -d <DB_NAME> -c "CREATE ROLE <ADMIN_ROLE> NOLOGIN NOINHERIT"
cd <RELEASE_DIR>/candidate && <VENV>/bin/python3 -B -c "import sys
from kalillac_db.commercial_catalog import migration
from kalillac_db.admin_privileges import ADMIN_COLUMN_GRANTS_0034 as later
role = sys.argv[1]
print('SET ROLE ' + sys.argv[2] + ';')
for s in [*migration('0032_commercial_support_admin').admin_grant_statements(role),
          *('GRANT %s ON TABLE kalillac.%s TO %s' % (p, t, role) for t, p in later.items())]:
    print(s + ';')" <ADMIN_ROLE> <OWNER_ROLE> > "$HOME/admin-grants.sql"
sudo -u postgres psql -X -p <DB_PORT> -d <DB_NAME> -v ON_ERROR_STOP=1 -1 < "$HOME/admin-grants.sql" && rm "$HOME/admin-grants.sql"
```

`<OWNER_ROLE>` is the schema owner role (`KALILLAC_MIGRATION_OWNER_ROLE`; staging: `kalillac_stg_owner`). Read the
file before running it: it must contain only `GRANT ... TO <ADMIN_ROLE>` lines after `SET ROLE`. It holds no secret,
so it stays in the operator's own home directory, which their shell can read and redirect without privilege.

**The login**, created by the `postgres` superuser (a non-superuser with `CREATEROLE` would keep an implicit
membership, which start-up refuses):

```
sudo -u postgres psql -p <DB_PORT> -d <DB_NAME>
  CREATE ROLE <ADMIN_LOGIN> LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  GRANT CONNECT ON DATABASE <DB_NAME> TO <ADMIN_LOGIN>;
  GRANT <ADMIN_ROLE> TO <ADMIN_LOGIN>;
```

Grant nothing else: no other membership, no table grant, no `CREATE`. Restrict the login to this database in
`pg_hba.conf`, above the generic `host all all` lines, and reload (`SELECT pg_reload_conf();`):

```
host  <DB_NAME>  <ADMIN_LOGIN>  127.0.0.1/32  scram-sha-256
host  all        <ADMIN_LOGIN>  all           reject
```

Then the password, from the operator's ordinary shell (every privileged file is read by the tools as root, never
by a shell redirect):

```
sudo python3 -I <REL>/deploy/staging/digitalocean/install_credential.py postgres-login \
  <ADMIN_DIR>/kalillac_admin_database_url login=<ADMIN_LOGIN> port=<DB_PORT> database=<DB_NAME>
sudo python3 -I <REL>/deploy/admin/db_login.py apply <ADMIN_DIR>/kalillac_admin_database_url
                                                       # ADMIN_LOGIN_APPLIED
```

The password is generated by the installer and never displayed, typed, echoed or put on a command line. It goes
only into the root-only URL file (root:root 0600, published without replacing anything; `<ADMIN_DIR>` and every
directory above it must be root-owned and writable by nobody else). `db_login.py apply` sends PostgreSQL only its
SCRAM-SHA-256 verifier (as `postgres`, on stdin), then requires the login to authenticate over 127.0.0.1 with the
stored password, as the service connects, and a wrong one to be explicitly rejected by PostgreSQL (a timeout or
a failed connection proves nothing). Only then does it remove the
`.scram.sql` file. Anything else prints `DB_LOGIN_REFUSED` and removes nothing: fix the cause (role, cluster,
`pg_hba.conf`) and run `apply` again.

**Check the boundary.** The complete check is the server's own, at every start (section 4). As a quick
independent look, both of these must fail with `permission denied`:

```
psql "host=127.0.0.1 port=<DB_PORT> dbname=<DB_NAME> user=<ADMIN_LOGIN>" \
  -c "SELECT count(*) FROM kalillac.messages" -c "SELECT * FROM kalillac.users LIMIT 1"
```

A connection to `postgres` as `<ADMIN_LOGIN>` must be rejected by `pg_hba.conf`.

## 3. The owner token and the settings

Create the token **on the owner's computer**, never on the server:

```
python3 -c "import hashlib, secrets; t = secrets.token_urlsafe(32); print('token ', t); print('sha256', hashlib.sha256(t.encode()).hexdigest())"
```

Keep the token in the owner's password manager only, then clear the terminal. Only the 64-character digest goes to
the server. The ops API token (OPS-9) must be a different token with its own digest.

```
install -o root -g root -m 0600 <RELEASE_DIR>/deploy/admin/owner-admin.env.template <ADMIN_DIR>/owner-admin.env
sudoedit <ADMIN_DIR>/owner-admin.env            # every <PLACEHOLDER>
grep -E '^(KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED|KALILLAC_PRICE_|KALILLAC_FINANCE_)' <the service's settings file> \
  >> <ADMIN_DIR>/owner-admin.env
grep -v '^#' <ADMIN_DIR>/owner-admin.env | grep -c '<'                                  # 0
grep -v '^#' <ADMIN_DIR>/owner-admin.env \
  | grep -E '^KALILLAC_(ADMIN_(HOST|PORT|ALLOW_NON_LOOPBACK|ALLOWED_HOSTS)|BILLING_ENABLED|V1_OPERATOR_)|KEY|SECRET|PASSWORD|postgresql'
                                                                                         # prints nothing
```

The service's settings file is `DIR/settings.env` on staging, or the production service's `EnvironmentFile`. The
copied finance lines let `/finance` show the ceilings and `admin_configuration_agrees`. They hold no secret.

## 4. Install, start and verify

```
cp <RELEASE_DIR>/deploy/admin/kalillac-owner-admin.service.template /etc/systemd/system/<UNIT_NAME>-owner-admin.service
sudoedit /etc/systemd/system/<UNIT_NAME>-owner-admin.service          # every <PLACEHOLDER>
grep -v '^#' /etc/systemd/system/<UNIT_NAME>-owner-admin.service | grep -c '<'   # 0
systemctl daemon-reload
systemd-analyze security <UNIT_NAME>-owner-admin.service | tail -n 1  # record the exposure score
systemctl start <UNIT_NAME>-owner-admin
systemctl is-active <UNIT_NAME>-owner-admin                           # active
journalctl -u <UNIT_NAME>-owner-admin -n 20 --no-pager                # no "refused:" line
ss -ltnp | grep ':<ADMIN_PORT> '                                      # 127.0.0.1:<ADMIN_PORT> only
```

Any `refused: ...` line means start-up stopped with exit 2. The unit then stays failed and is not restarted. The
line names a setting or says that the login or its grants could not be verified, never a value. Fix the cause,
then `systemctl reset-failed` and `systemctl start`. The same applies after a boot during which PostgreSQL was
not yet reachable. Enable it with `systemctl enable` only once the acceptance has passed.

## 5. Reaching it

From the owner's computer:

```
ssh -N -L 8070:127.0.0.1:<ADMIN_PORT> <owner>@<server>
```

Then open `http://127.0.0.1:8070/admin/dashboard`, type the token (and the ops token for the operations panels),
and check that `GET /admin/v1/health` shows `ok: true` and `database: ok`. For scripted evidence:

```
read -rs ADMIN_TOKEN        # paste; nothing is echoed or kept in history
curl -sS -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8070/admin/v1/health
```

Never open the port in a firewall, a reverse proxy or Cloudflare, and never set
`KALILLAC_ADMIN_ALLOW_NON_LOOPBACK`. From any other machine, `curl http://<server>:<ADMIN_PORT>/` must fail to
connect.

## 6. Rotation and revocation

* **Owner token:**
  1. Create a new token and digest (section 3) and replace the `KALILLAC_ADMIN_TOKEN_SHA256` line.
  2. `systemctl restart <UNIT_NAME>-owner-admin`. The old token now gets `401 not_authenticated` and the new one
     `200`.
  3. Reload the dashboard and update the password manager.

  Rotate it when someone who held it no longer should, on any suspicion of exposure, and together with the ops
  token (OPS-9).
* **Database password.** The working password is never removed before its replacement is proven:
  1. `sudo python3 -I <REL>/deploy/staging/digitalocean/install_credential.py postgres-login
     <ADMIN_DIR>/kalillac_admin_database_url.next login=<ADMIN_LOGIN> port=<DB_PORT> database=<DB_NAME>`
     (a new generated password, never displayed).
  2. `sudo python3 -I <REL>/deploy/admin/db_login.py rotate <ADMIN_DIR>/kalillac_admin_database_url` must print
     `ADMIN_LOGIN_ROTATED`: the current password authenticated first, the new verifier is installed, the new
     password authenticates and the replaced one is explicitly rejected. The replaced file is kept as
     `….previous`. On
     `ROTATION_FAILED_PREVIOUS_RESTORED` the current verifier was set again and authenticates, and no file changed:
     the service keeps working; find the cause before trying again. An interrupted `rotate` (after the verifier
     change, after keeping `.previous`, or after promoting `.next`) is finished by running it again, or undone
     with `restore-previous` (`apply` if no `.previous` exists yet). The previous file is never removed by it.
  3. `systemctl restart <UNIT_NAME>-owner-admin` and verify it (section 4: active, no `refused:` line, health
     `database: ok`).
  4. Only then `sudo python3 -I <REL>/deploy/admin/db_login.py discard-previous <ADMIN_DIR>/kalillac_admin_database_url`.
     If the service does not verify: `db_login.py restore-previous` (the previous password is set again, proven and
     put back), restart, and verify. `DB_LOGIN_RESTORE_FAILED` (exit 3): stop the service and keep both files; no
     password is ever lost by this procedure.
* **Emergency revocation:**
  1. `systemctl stop <UNIT_NAME>-owner-admin`.
  2. `ALTER ROLE <ADMIN_LOGIN> NOLOGIN;`.
  3. `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '<ADMIN_LOGIN>';`.

  The spending hold can still be changed with `tools/finance_ledger_admin.py` (migration login).
* **Any change to roles or grants:** restart the service. The privilege check runs only at start-up.

## 7. Releases and maintenance

The unit names one release directory. Before `window.sh`, `activate.sh`, `reconfigure.sh` or a restore, stop the
service, so that no administration session holds locks or acts on a schema that is changing:
`systemctl stop <UNIT_NAME>-owner-admin`. Afterwards, point `WorkingDirectory=` (and `<VENV>` if it changed) at
the release now serving, then run `daemon-reload` and `start`. The start-up check then re-verifies the boundary
against the new schema.

## Owner decisions

| Id | Decision | Default here |
| --- | --- | --- |
| ADM-1 | Whether the administration server may act on Stripe (reconcile, cancel) and request closures. Enabling it means giving this host the Stripe secret key (`stripe_secret_key` and `stripe_webhook_secret` credentials and the billing settings), outbound access to `api.stripe.com` (the unit allows loopback only), and the V1 operator credential readable by `<ADMIN_USER>`. `docs/OWNER_ADMIN_API.md` recommends keeping the operator credential with a different user. | Off. Use the Stripe Dashboard and `tools/v1_account_support.py`. |
| ADM-2 | `KALILLAC_ADMIN_PLAN_PRICE_USD`, the list price for the revenue estimate | The Stripe Price's amount |
| OPS-9 | Who holds the admin and ops tokens; when they are rotated | The owner only; rotated together |
